"""Folder-aware album identity for recovering a loosely-organized catalog.

A directory's files are grouped by ``release_match_key(album_tag)``; how the
directory maps to albums depends on its shape (``assign_dir_albums``):

* **FOLD** to ONE album titled by the folder, credited to Various Artists (or the
  sole artist), when the directory is a *reshapeable mix* (some group's track
  numbers aren't a contiguous per-disc 1..N — fragments of different sources —
  AND it isn't merely one real album by one artist) or a *loose per-track dump*
  (>=2 groups, each a single track — a genre/favourites pile or per-track
  mistagging). Tracks are renumbered by filename only when positions collide.
* **SPLIT** into one album per group when there are >=2 clean groups and it isn't
  a fold — a box set (each disc a real album) or a singles collection. A group
  sitting on a single non-1 disc is renormalised to disc 1 so a split-out
  sub-album looks like a standalone release.
* Otherwise (one group, not a fold) the directory is a plain single album and is
  left to the caller's default per-file path.

A group a fold or a missing album tag would title by its folder is an
artist's LOOSE tracks instead when the folder's name says no album is there
(SINGLES-1, B-400): all of an artist's such groups, in whatever folders, are
one album (`uuid_utils.loose_album_uuid`), each folder one copy of it. The
canon's binding of a copy to a release is an input here, never a second
writer: a copy it bound stays, or leaves the loose tracks, as that album.

An album of several discs, in one folder or in sibling ones, is called what
its discs' tags share, never after one of them (``shared_title``, DISC-NAME-1):
the title this module gives a folder's files is their copy's own, and what the
copies of an album make of its name is ``scanner.name_by_discs``.

Per-track artist/title stay from each file's own tags, so track identity and
dedupe are unchanged; a VA-credited fold falls out of the MB release-group canon,
which is what stops a mix from stealing a real album's identity. Best-effort:
deluxe editions with continuous cross-disc numbering classify as a fold —
acceptable for recovery, and canon re-derives real titles downstream. Read by
the scanner, for every folder it imports, and by the canon (``dir_disc``,
``group_key``).

``files_name`` is the album page's: what the files call an album MusicBrainz
calls otherwise. Nothing is stored or grouped by it.
"""

import os
import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from typing import Callable, Collection, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Set, Tuple

from compare_key import fold
from discography import release_match_key
from uuid_utils import normalize

VARIOUS_ARTISTS = "Various Artists"
# A credit that names no artist: never anyone's loose tracks
_NO_ARTIST = frozenset(normalize(n) for n in (VARIOUS_ARTISTS, "Various", "VA", "Various Artist"))

# What a ripper with no network writes for an album: no album tag at all, or
# every untagged disc of a library would be one album in as many copies
_NO_ALBUM = normalize("Unknown Album")

# An artist's loose tracks (SINGLES-1, B-400): the groups the folder rule
# would title by a folder whose name says no album is there — the artist's
# own name, or a bracketed mark (`[TR24]`, `[MP3]`, `[bandcamp]`) — form ONE
# album per artist, whatever folders they sit in (uuid_utils.
# loose_album_uuid). LOOSE is such a group's raw title (album_variants.
# raw_title): group_key keeps it as itself, and no tag's key is it (_album_key
# folds every '#' away), so an album tagged "Loose" never meets it.
# LOOSE_NAME is what the album is called (the owner's Q1, 2026-12-14); it is
# not in the id, so renaming it is an UPDATE of the rows' titles.
LOOSE = "#loose"
LOOSE_NAME = "Other tracks"
_BRACKET_MARK_RE = re.compile(r"^\[[^\]]*\]$")

# A disc/CD/part marker plus the descriptive subtitle and catalog junk that
# trails it, to END of string: "Ummagumma CD1 Live Album (2011, 50999…)",
# "Here Lies Love - Disc Two", "The Maze To Nowhere / Part 2" all reduce to the
# base album. release_match_key only strips a bare "CD1"/"(Disc 2)" token, so on
# its own it would split a real multi-disc album into separate albums. A *volume*
# marker is deliberately NOT here — "Vol.1"/"Vol.2" denote separate releases in a
# series (Ambient Highway), which must stay distinct.
# No word boundary after the marker — "CD1" has none between "cd" and "1".
_MARK_HEAD = (
    r"[\s\-–—/.,:]*(?P<open>[\(\[（［])?\s*\b(?:%s)\s*\.?\s*"
    r"(?P<disc>\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b"
)
_DISC_HEAD = _MARK_HEAD % "cd|disc|disk|lp|pt|part|диск"
_DISC_TAIL_RE = re.compile(_DISC_HEAD + r".*$", re.IGNORECASE)
# The marker alone, "of 2" with it, and the bracket it closes where it opened one
_DISC_MARK_RE = re.compile(
    _DISC_HEAD + r"(?P<of>\s*(?:of|/|из)\s*\d+\b)?(?P<close>\s*[\)\]）］])?", re.IGNORECASE)
# What numbers the parts of ONE album as a disc does, where it ends their
# titles (shared_title). It is no disc to the album key above: two volumes are
# two albums, and nothing joins them by this
_VOLUME_END_RE = re.compile(
    _MARK_HEAD % "vol|volume|том|часть|частина" + r"\s*[\)\]）］]?\s*$", re.IGNORECASE)
_DVD_TAIL_RE = re.compile(
    r"[\s\-–—/.,:]*[\(\[（［]\s*(?:dvd|blu-?ray|bonus\s+dvd)\s*[\)\]）］]\s*$",
    re.IGNORECASE,
)


# A folder named as one disc of an album (CD1, Disc 2, Диск 2, LP 3, Side A): a
# multi-disc album kept a folder a disc. The canon's edition folding and the
# scanner's folder rule (a disc folder joins its siblings' album) both read it.
_DIR_DISC_RE = re.compile(r"^(?:cd|disc|disk|lp|side|диск)\s*[-_.]?\s*(\d+|[a-d])(?![\w])", re.IGNORECASE)


def dir_disc(directory_path: str):
    last = (directory_path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    m = _DIR_DISC_RE.match(last.strip())
    return m.group(1).lower() if m else None


_CLOSES = dict(zip("([（［", ")]）］"))


def _closed(title: str) -> str:
    """The title with the brackets a cut left open closed ("Harbour (Limited
    Edition" of "Harbour (Limited Edition CD1)")."""
    due: List[str] = []
    for c in title:
        if c in _CLOSES:
            due.append(_CLOSES[c])
        elif due and c == due[-1]:
            due.pop()
    return title + "".join(reversed(due))


class _Unmarked(NamedTuple):
    disc: str       # what the mark says: "2", "two", "dvd"; "" for a title with none
    without: str    # the title less the mark alone: "X (CD1) [Mono]" → "X [Mono]"
    before: str     # the title up to the mark: "X CD1 The Concert" → "X"


def _unnumbered(title: Optional[str]) -> _Unmarked:
    """As _unmarked, of the volume's mark a title ends in."""
    whole = " ".join((title or "").split())
    m = _VOLUME_END_RE.search(whole)
    if m is None:
        return _Unmarked("", whole, whole)
    before = _closed(whole[:m.start()])
    return _Unmarked(m["disc"].lstrip("0").lower(), before, before)


def _unmarked(title: Optional[str]) -> _Unmarked:
    whole = " ".join((title or "").split())
    t = _DVD_TAIL_RE.sub("", whole)
    m = _DISC_MARK_RE.search(t)
    if m is None:
        return _Unmarked("dvd" if t != whole else "", t, t)
    before = _closed(t[:m.start()])
    if m["open"] and not m["close"]:        # "(Disc 1: The Concert)": its subtitle is in the mark's bracket
        without = before
    else:
        without = _closed(t[:m.start()] + t[m.end() if m["open"] else max(m.end("disc"), m.end("of")):])
    return _Unmarked(m["disc"].lstrip("0").lower(), without.lstrip(" -–—/.,:"), before)


def shared_title(titles: Iterable[str]) -> Optional[str]:
    """The title of an album whose files' album tags are ``titles``: the one
    tag, or, of the discs of one album ("X (CD1)", "X (CD2)"), what their tags
    share once each has lost its disc's mark (DISC-NAME-1, B-648) — with what
    follows the mark where they share that too ("X (CD1) [Mono]"), else up to
    the mark: a disc's own subtitle ("X CD1 The Concert") names the disc. A
    part or a volume that ends the titles is such a mark here: the files are
    one album already, and it is named by none of its parts. "" where nothing
    is left ("Disc 1", "Disc 2"): they name no album. None where the tags
    differ by more than the mark, or say one disc alone: they share no name."""
    tags = sorted({t.strip() for t in titles})
    if len(tags) < 2:
        return tags[0] if tags else None
    for unmarked in (_unmarked, _unnumbered):
        read = [unmarked(t) for t in tags]
        if len({r.disc for r in read}) < 2:
            continue
        for form in ("without", "before"):
            left = [getattr(r, form) for r in read]
            if len({normalize(t) for t in left}) == 1:
                return min(left)
    return None


def disc_names(title: Optional[str]) -> Set[str]:
    """What a title may be told by once its disc's mark, or its volume's, is
    off, as identity compares it: two titles that share one differ by a mark at
    most."""
    r = _unmarked(title)
    return {normalize(t) for t in (r.without, r.before, _unnumbered(title).before)}


def group_key(album_title: Optional[str], album_credit: Optional[str]) -> Tuple[str, str]:
    """A copy's raw group: the album key a folder's files are grouped by
    (_album_key: disc and part markers folded) and the album credit's
    identity. A file whose assignment has the key of a copy its folder — or,
    for a disc folder, a sibling disc folder — already holds belongs to that
    copy's album, wherever the canon has moved it since. A loose group's
    title (LOOSE) is its own key."""
    key = LOOSE if album_title == LOOSE else _album_key(album_title)
    return key, normalize((album_credit or "").strip())


def tag_left(title: Optional[str], gone: Collection[Optional[str]], left: Iterable[Optional[str]]) -> Optional[str]:
    """What a copy is called once files of it are gone, theirs the album tags
    `gone`: where its title was one of these, what the files `left` call their
    album, if they name one. Any other title stands."""
    said = sorted({t.strip() for t in left if _album_key(t) and normalize(t) != _NO_ALBUM})
    if title not in gone or title in said or len({_album_key(t) for t in said}) != 1:
        return title
    return said[0]


def bracket_mark(name: Optional[str]) -> bool:
    """A folder named by a bracketed mark (`[TR24]`, `[MP3]`, `[VA]`): a
    format, a source or a pile, never an album's title."""
    return bool(_BRACKET_MARK_RE.match((name or "").strip()))


def _folder_names(directory_path: str) -> List[str]:
    """The folder names of a path, its leaf first."""
    parts = (directory_path or "").replace("\\", "/").rstrip("/").split("/")
    return [p for p in reversed(parts) if p]


def lifted_title(directory_path: str) -> str:
    """The title a copy the rule nominated takes when the canon binds it to
    a release (SINGLES-1 §9): its folder's name — for a bracketed leaf
    (`Album Title/[TR24]`) the nearest ancestor's that is no bracket mark,
    which names the release where a mark names its format."""
    names = _folder_names(directory_path)
    return next((n for n in names if not bracket_mark(n)), names[0] if names else "")


def folder_title(directory_path: str, credit: Optional[str],
                 in_library: Callable[[str], bool]) -> Optional[str]:
    """The album a folder names whose discs' tags name none (_album_key's "":
    "Disc 1", "Disc 2"): its lifted_title. None where the folder names none
    either: a disc's or a bracket's mark, the artist's own name (_loose_credit
    reads it so), or no folder inside the library — its root, or one above it."""
    name = lifted_title(directory_path)
    if not _album_key(name) or bracket_mark(name) or normalize(name) == normalize(credit or ""):
        return None
    path = directory_path.replace("\\", "/").rstrip("/")
    while _basename(path) != name:
        path = path.rpartition("/")[0]
    return name if in_library(path) else None


def _numbered_tracklist(group: List[dict]) -> bool:
    """The group's files number a tracklist of their own: every file
    numbered, each disc a run 1..N, two files at least — an untagged
    self-titled album, never a pile of loose tracks."""
    if len(group) < 2 or any(f["track"] is None for f in group):
        return False
    per_disc: dict = defaultdict(list)
    for f in group:
        per_disc[f["disc"] or 1].append(f["track"])
    return all(sorted(nums) == list(range(1, len(nums) + 1)) for nums in per_disc.values())


def _loose_credit(folder_name: str, container: str, credit: str, group: List[dict],
                  untagged: bool) -> Optional[str]:
    """The artist whose loose tracks a group titled by its folder is
    (SINGLES-1 §3.1), else None. Its folder's name says no album is here —
    the group's one credited artist's name, or a bracketed mark — or, for a
    group credited to Various Artists, its container folder (the folder, or
    a bracketed leaf's parent) names an artist credited on one of its files
    (an artist's remixes and features, the owner's Q3), who is then the
    credit. An untagged group that numbers a tracklist of its own stays an
    album (an untagged self-titled rip). The owner's own words for a folder
    ("other", "best", "Singles") name no artist and are no mark: they stay."""
    if untagged and _numbered_tracklist(group):
        return None
    if credit != VARIOUS_ARTISTS:
        if normalize(credit) in _NO_ARTIST:
            return None
        if bracket_mark(folder_name) or normalize(folder_name) == normalize(credit):
            return credit
        return None
    want = normalize(container)
    if want in _NO_ARTIST:
        return None
    for f in group:
        for name in (f["artist_key"], f.get("artist")):
            if name and name.strip() and normalize(name) == want:
                return name.strip()
    return None


def _album_key(title: Optional[str]) -> str:
    """Stricter sibling of ``release_match_key`` for deciding whether two files
    in one folder are the same album: also folds any disc/part marker (digit,
    roman, or spelled-out) and the subtitle trailing it, so a real multi-disc
    release groups as one album rather than splitting. Used only here; the canon
    keeps the plain ``release_match_key``. "" — no album tag, or one that is a
    disc's or an edition's mark alone — groups a folder's files as every key
    does: they name no album, and the folder does."""
    t = (title or "").strip()
    t = _DVD_TAIL_RE.sub("", t)
    t = _DISC_TAIL_RE.sub("", t)
    return release_match_key(t)


# How a person reads two names of an album (files_name). A name's parts: what
# its brackets, a colon, a dash between spaces or a slash hold apart
_PART_CUT_RE = re.compile(r"[\[\](){}（）［］…]|[.:|;,?!]+(?=\s|$)|\s+[-–—]+\s+|\s*/\s*")
_IN_BRACKETS_RE = re.compile(r"[\[(（［{].*?(?:[\])）］}]|$)")
_NUMERALS = {word: str(n)
             for words in ("i ii iii iv v vi vii viii ix x", "one two three four five six seven eight nine ten")
             for n, word in enumerate(words.split(), 1)}
_NUMBER_WORD_RE = re.compile(
    r"\b(?:volume|vol|part|pt|no|том|часть|частина)\b\.?\s*(?=(?:\d+|%s)\b)" % "|".join(_NUMERALS), re.IGNORECASE)
_FORMAT_WORDS = frozenset(
    "ep lp cd dvd sacd vinyl single maxi promo album original motion picture soundtrack ost score "
    "remaster remastered deluxe expanded anniversary edition version".split())
_JOINING_WORDS = frozenset("the a an and of by with s".split())


def _parts(name: str, off: FrozenSet[str], ends: FrozenSet[str]) -> List[str]:
    """A name's parts as same_name compares them, each its letters run
    together, less the words `off` and, at its two ends, the words `ends`. A
    year alone is a part only of a name that has no other: it is the
    reissue's."""
    parts = []
    for part in _PART_CUT_RE.split(_NUMBER_WORD_RE.sub("", name)):
        words = [_NUMERALS.get(w, w) for w in fold(re.sub("[&+]", " and ", part)).split() if w not in off]
        first = next((i for i, w in enumerate(words) if w not in ends), None)
        if first is not None:
            last = next(i for i in range(len(words), 0, -1) if words[i - 1] not in ends)
            words = words[first:last]
        if words:
            parts.append("".join(words))
    return [p for p in parts if not (p.isdigit() and len(p) > 2)] or parts


def _names_more(parts: List[str], whole: str) -> bool:
    """The name of these parts is ``whole`` and more said beside it — but no
    number: "Harbour, Vol. 2" is no "Harbour"."""
    return any("".join(parts[i:j]) == whole and not any(p.isdigit() for p in parts[:i] + parts[j:])
               for i in range(len(parts)) for j in range(i + 1, len(parts) + 1))


def same_name(one: str, other: str, artists: List[str]) -> bool:
    """Two names a person takes for one album's: they differ in case, spaces,
    punctuation, accents or a misspelt letter; by a disc's mark, a format's
    word or the artist's own name; or one is the other with more said beside it
    ("Harbour (2011, Japan)", "Harbour: The Sessions"). A number tells two
    names apart, and so does any other word within a part ("The Legendary
    Harbour")."""
    if "".join(fold(one).split()) == "".join(fold(other).split()):
        return True
    ends = _JOINING_WORDS.union(*(fold(a).split() for a in artists))
    one, other = (_unmarked(t).before or t for t in (one, other))
    for off, bracketed in ((frozenset(), True), (_FORMAT_WORDS, True), (_FORMAT_WORDS, False)):
        p, q = (_parts(t if bracketed else _IN_BRACKETS_RE.sub(" ", t), off, ends)
                for t in (one, other))
        if not p or not q:
            continue
        a, b = "".join(p), "".join(q)
        if a == b or set(p) == set(q):
            return True
        if (min(len(a), len(b)) > 4 and re.findall(r"\d", a) == re.findall(r"\d", b)
                and SequenceMatcher(None, a, b).ratio() >= 0.9):
            return True
        if _names_more(p, b) or _names_more(q, a):
            return True
    return False


def files_name(tags: List[str], title: str, artists: List[str]) -> Optional[str]:
    """What the files call an album the page calls ``title``, where a person
    would take the two for different names; None where he would not. ``tags``:
    the album tag of each file that has one. One file named as the page is says
    that nothing was renamed. Discs of one album are named by what their tags
    share (shared_title); files that agree on no name have none to tell: a pile
    titled by its folder, or discs each named its own way, which their headers
    say. So has a tag that names no album ("CD1")."""
    names = Counter(tags)
    if not names or any(same_name(t, title, artists) for t in names):
        return None
    name = shared_title(names)
    if name is None:
        name = max(sorted(names), key=names.__getitem__)
        if not all(same_name(t, name, artists) for t in names):
            return None
    if not _album_key(name) or normalize(name) == _NO_ALBUM or same_name(name, title, artists):
        return None
    return name


def folder_album_artist(artist_keys: List[Optional[str]]) -> str:
    """``VARIOUS_ARTISTS`` when the folder credits ≥2 distinct artists, else the
    single one. Each key is a file's ``album_artist`` (falling back to its track
    artist); distinctness uses the same ``normalize`` as ``album_uuid``."""
    seen = {}
    for k in artist_keys:
        k = (k or "").strip()
        if k:
            seen.setdefault(normalize(k), k)
    if len(seen) >= 2:
        return VARIOUS_ARTISTS
    return next(iter(seen.values()), VARIOUS_ARTISTS)


def folder_is_mix(tracks: List[Tuple[Optional[str], Optional[int], Optional[int]]],
                  key: Callable[[Optional[str]], str] = _album_key) -> bool:
    """``tracks`` = ``(album_tag, disc_number, track_number)`` per file. A folder
    is a MIX when any album group's positions aren't a contiguous per-disc 1..N
    (empty track → 1) — fragments of different albums rather than whole albums.
    Every group clean → real album(s), not a mix."""
    groups: dict = defaultdict(lambda: defaultdict(list))
    for album, disc, track in tracks:
        groups[key(album)][disc or 1].append(track or 1)
    for per_disc in groups.values():
        for nums in per_disc.values():
            if sorted(nums) != list(range(1, len(nums) + 1)):
                return True
    return False


def is_reshapeable_mix(tracks: List[Tuple[Optional[str], Optional[int], Optional[int]]],
                       artist_keys: List[Optional[str]],
                       key: Callable[[Optional[str]], str] = _album_key) -> bool:
    """A folder worth collapsing into a single folder album: it's a MIX
    (``folder_is_mix``) AND not merely one real album by one artist — those are
    left alone even when oddly numbered (vinyl with no track tags, a 2-disc set
    with continuous numbering). So: fragments AND (≥2 artists OR ≥2 album tags).
    A genuine single-artist "favourites" folder qualifies (≥2 album tags)."""
    if not folder_is_mix(tracks, key):
        return False
    if folder_album_artist(artist_keys) == VARIOUS_ARTISTS:
        return True
    return len({key(a) for a, _d, _t in tracks if (a or "").strip()}) >= 2


def has_duplicate_positions(positions: List[tuple]) -> bool:
    """True when the same ``(disc, track)`` appears twice — the numbers can't
    order the album. The renumber trigger: a clean unique sequence is never
    touched, so real track orders are preserved."""
    seen = set()
    for p in positions:
        if p in seen:
            return True
        seen.add(p)
    return False


def _basename(path: Optional[str]) -> str:
    return os.path.basename((path or "").replace("\\", "/").rstrip("/"))


def _rep_title(group: List[dict]) -> str:
    """The group's representative album title: most common raw tag, ties broken
    lexicographically so the choice is deterministic across runs."""
    counts = Counter((f["album"] or "").strip() for f in group if (f["album"] or "").strip())
    if not counts:
        return ""
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _rep_artist(group: List[dict]) -> str:
    """The group's album-credit: the credit that holds a strict majority of the
    files, else Various Artists. A release inconsistently credited ("Lemonchill"
    5× vs "Kota & Lemonchill" 4×) is one album by its dominant credit; a genuine
    compilation (every track a different artist, no album_artist) has no majority
    and is Various Artists. ``artist_key`` is matched by normalized identity, the
    original spelling returned."""
    counts: Counter = Counter()
    spelling: dict = {}
    for f in group:
        k = (f["artist_key"] or "").strip()
        if k:
            nk = normalize(k)
            counts[nk] += 1
            spelling.setdefault(nk, k)
    if not counts:
        return VARIOUS_ARTISTS
    nk, n = counts.most_common(1)[0]
    return spelling[nk] if n * 2 > sum(counts.values()) else VARIOUS_ARTISTS


def assign_dir_albums(
    directory_path: str, files: List[dict], bound: Optional[Dict[str, Tuple[str, str]]] = None,
    nominate: bool = True, key: Callable[[Optional[str]], str] = _album_key,
) -> Optional[Dict[str, Tuple[str, str, Optional[int], Optional[int]]]]:
    """Map each file in a directory to ``(album_title, album_artist,
    track_override, disc_override)``, or ``None`` when the directory is a plain
    single album that needs no reshaping (the caller keeps each file's own tags).

    ``files`` is a list of ``{album, disc, track, artist_key, artist, path}``
    (``artist``, the track artist, is read only by the loose rule). A
    ``track``/``disc`` override of ``None`` means "keep the file's own value".
    See the module docstring for the FOLD vs SPLIT decision. An album tag
    that says "Unknown Album" is none.

    A group the folder would title (a fold, or a group with no album tag) is
    an artist's loose tracks when its folder's name says no album is here
    (_loose_credit): it takes the title LOOSE and that artist as its credit.
    The canon has the last word (SINGLES-1 §9): ``bound`` maps each file of
    the folder that sits in a copy whose album the canon bound to a release
    (scanner.bound_files) to that copy's raw group — a copy found as a folder
    album, or one the canon lifted out of the artist's loose tracks under its
    lifted_title — and a group holding such a file keeps that copy's group,
    whatever credit an older scan stored for it. ``nominate`` False is the
    rule before SINGLES-1: what an older copy was minted under
    (scanner.backfill_variant_groups). ``key`` is the album key the tags are
    grouped by: another one than today's is album_titles_v1's alone
    (canon.album_titles), which asks what the key of before made of a folder.
    """
    if nominate:
        files = [{**f, "album": None} if normalize(f["album"] or "") == _NO_ALBUM else f for f in files]
    bound = bound or {}
    folder_name = os.path.basename((directory_path or "").replace("\\", "/").rstrip("/"))
    names = _folder_names(directory_path)
    container = names[1] if bracket_mark(folder_name) and len(names) > 1 else folder_name

    def placed(title: str, credit: str, group: List[dict], untagged: bool) -> Tuple[str, str]:
        if not nominate:
            return title, credit
        loose = _loose_credit(folder_name, container, credit, group, untagged)
        if loose is None:
            return title, credit
        held = Counter(bound[f["path"]] for f in group if f["path"] in bound)
        return held.most_common(1)[0][0] if held else (LOOSE, loose)

    groups: Dict[str, List[dict]] = defaultdict(list)
    for f in files:
        groups[key(f["album"])].append(f)

    tracks = [(f["album"], f["disc"], f["track"]) for f in files]
    akeys = [f["artist_key"] for f in files]
    all_singleton = len(groups) >= 2 and all(len(g) == 1 for g in groups.values())
    fold = is_reshapeable_mix(tracks, akeys, key) or all_singleton

    # A plain single album the scanner's per-file path already gets right — one
    # release key, one non-empty title, one credit — needs no override. Anything
    # else falls through: >=2 groups, a fold, or intra-group title/credit variance
    # that would otherwise fragment one folder into several albums (a collab
    # tagged two ways, a multi-disc release with per-disc titles, untagged files).
    if not fold and len(groups) == 1:
        g = next(iter(groups.values()))
        titles = {(f["album"] or "").strip() for f in g}
        artists = {normalize(f["artist_key"] or "") for f in g}
        if len(titles) == 1 and "" not in titles and len(artists) == 1:
            return None

    if fold:
        title, artist = placed(folder_name, folder_album_artist(akeys), files, untagged=False)
        renumber = has_duplicate_positions([(f["disc"], f["track"]) for f in files])
        order: Dict[str, int] = {}
        if renumber:
            for i, f in enumerate(sorted(files, key=lambda x: _basename(x["path"]).lower()), 1):
                order[f["path"]] = i
        return {f["path"]: (title, artist,
                            order.get(f["path"]) if renumber else None,
                            1 if renumber else None)
                for f in files}

    out: Dict[str, Tuple[str, str, Optional[int], Optional[int]]] = {}
    for g in groups.values():
        tagged = _rep_title(g)
        title, artist = (tagged, _rep_artist(g)) if tagged else \
            placed(folder_name, _rep_artist(g), g, untagged=True)
        # A sub-album that occupies one non-1 disc within the box reads as disc 1
        # once it stands alone; a genuinely multi-disc group keeps its numbering.
        discs = {(f["disc"] or 1) for f in g}
        flatten_disc = 1 if (len(discs) == 1 and discs != {1}) else None
        for f in g:
            out[f["path"]] = (title, artist, None, flatten_disc)
    return out
