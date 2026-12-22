"""What a video's title says of the recording it holds, read against the track
that is asked for. Pure text: no search, no channel, no length but the offset it
is told.

A title is compared word by word, never as one run of letters: "Movement 1" is
in "Movement 10", "On" in "Long Distance". The readings of a title are cached,
because an album's listings are read once per row of its tracklist."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from typing import NamedTuple, Optional

from .base import _CREDIT_WORDS, _SAFE_VERSION_WORDS, TrackQuery, norm_key

TITLE_CAP = 100  # YouTube's hard limit on a video title

# Letters no decomposition folds, as catalogs without them write the name
_PLAIN_LETTERS = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ð": "d", "þ": "th", "æ": "ae", "œ": "oe", "ı": "i"})
_ROMAN = {f"{'x' * tens}{ones}": str(10 * tens + n) for tens in range(4)
          for n, ones in enumerate(("", "i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix"))}
# One word for the ways catalogs write it ("Symphonie Nr. 5 c-Moll"); a letter
# alone is no numeral here
_ONE_WORD = {**{r: n for r, n in _ROMAN.items() if len(r) > 1},
             "parts": "part", "nr": "no", "moll": "minor", "dur": "major"}
# Alone, a letter is a numeral only after the word that numbers it, or before
# the stop of a movement's number: "Part I", "I. Allegro" — not "I Am"
_NUMBERED_RE = re.compile(r"\b((?:parts?|section|movement|mvt|vol|volume)\b\.?\s*)([ivx])\b|\b([ivx])(?=\.\s)")
_HALF_RE = re.compile(r"(ii|iii|vii|viii)([a-d])")          # "Section IIIA"
_PT_RE = re.compile(r"\bpts?\.?\s*(?=\d|[ivx]+\b)")
# A bracket inside a word is the word's own: "Wind(terlude)"
_BRACKETS_RE = re.compile(r"(?<!\S)(?:\((?:[^()]|\([^()]*\))*\)|\[[^\[\]]*\]|\{[^{}]*\}|【[^【】]*】)")
_SMALL_WORDS = frozenset(("a", "and", "at", "by", "for", "from", "in", "of", "on", "the", "to", "with"))
_GUEST_WORDS = frozenset(("feat", "ft", "featuring"))
# Scripts written without spaces have no word to align on
_UNSPACED_RE = re.compile("[\u3040-\u30ff\u3400-\u9fff\u0e00-\u0e7f]")

# What an uploader adds to a title that says nothing of the recording
_VIDEO_WORDS_RE = re.compile(
    r"\b(official|audio|video|music|lyrics?|(\w+ ){0,2}visuali[sz]er|hd|hq|4k|full song|studio|recording|vinyl|"
    r"sub|subs|subtitulad[ao]s?|espanol|letras?|legendado|traduccion|traducao|(19|20)\d\d)\b")

# What says the video is ANOTHER recording of the work, whoever's channel holds
# it: an artist's own channel carries concerts and sessions beside the albums,
# at nearly the albums' lengths
_TAKE_RE = re.compile(
    r"\b(?:(live|unplugged|acoustic|bbc|kexp|from the basement|tiny desk|performing|performs|rehearsal|karaoke|"
    r"(?<!original )mix|dub|re-?edit(?:ed)?|rework|acapella|a cappella|alternate|reprise|reaction|tutorial|lesson|"
    r"slowed|sped|reverb|nightcore|tuning|\d{3} ?hz)"
    r"|(concert|session|cover|tribute|remake|remix|instrumental|demo|outtake|backing track|transcription|tab)"
    r"(?:s|es|ed)?)\b")
# ... and in the languages a catalog's artists title their own uploads in
_ELSEWHERE_SAID = {"en vivo": "live", "en directo": "live", "ao vivo": "live", "dal vivo": "live", "en public": "live",
                   "acustico": "acoustic", "acustica": "acoustic", "acoustique": "acoustic", "akustik": "acoustic",
                   "en concierto": "concert", "en concert": "concert", "konzert": "concert",
                   "наживо": "live", "живьем": "live", "вживую": "live", "концерт": "concert", "акустика": "acoustic",
                   "ремикс": "remix", "ремікс": "remix", "кавер": "cover", "караоке": "karaoke", "минус": "karaoke"}
_ELSEWHERE_RE = re.compile(rf"\b({'|'.join(_ELSEWHERE_SAID)})\b")
_MONTH = (r"(?:jan|feb|mar|apr|abr|avr|may|mai|mag|jun|jui|giu|jul|lug|aug|ago|aou|sep|set|oct|okt|out|ott|nov|"
          r"dec|dez|dic)[^\W\d]*")
# ... as a day does, or a place: "Battery (Uncasville, CT - November 19, 2026)"
_ONE_NIGHT_RE = re.compile(
    r"\b(?:19|20)\d\d-\d\d-\d\d\b|\b\d{1,2}([./ ])\d{1,2}\1(?:19|20)\d\d\b|\b\d{1,2}([./])\d{1,2}\2\d\d\b|"
    rf"\b\d{{1,2}} {_MONTH}\.?,? (?:19|20)\d\d\b|\b{_MONTH}\.? \d{{1,2}}(?:st|nd|rd|th)?,? (?:19|20)\d\d\b|\s@\s")
A_NIGHT = "a night"
_PERFORMED_BY_RE = re.compile(r"\bperformed by (?:the )?(.+)")
# Of these, what names an evening: an album may be one
EVENING = frozenset(("live", "concert", "unplugged", "acoustic", "session", A_NIGHT))

# Words two titles may not differ in and still be one: "Part One" and "Part
# Two", "in C major" and "in C minor" are spelt more alike than most typos
_TELLING = frozenset("""
    one two three four five six seven eight nine ten eleven twelve
    first second third fourth fifth sixth seventh eighth ninth tenth
    major minor sharp flat""".split())
# How alike two spellings of one word, and of one title, are ("Lacker Boo" /
# "Laker Boo", "Cler Achel" / "Cher Achel")
_SAME_WORD, _SAME_TITLE = 0.7, 0.85
# From how many words a title is a work's, told in many ways, and how much of
# the shorter telling the longer one holds
_LONG_TITLE, _SHARED = 5, 0.7

# How a title names the work, best first; 0 = it names another
ALONE, AMONG, SPELT, MUTE = 4, 3, 2, 1


@lru_cache(maxsize=16384)
def folded(s: str) -> str:
    bare = "".join(ch for ch in unicodedata.normalize("NFD", s or "") if not unicodedata.combining(ch))
    return unicodedata.normalize("NFKC", bare).casefold().translate(_PLAIN_LETTERS).replace("&", " and ")


@lru_cache(maxsize=32768)
def words(s: str) -> tuple:
    """The words of a title or a name, as every catalog's spelling of it gives
    them: "&" is "and", "Pt. II" is "part 2"."""
    text = _NUMBERED_RE.sub(lambda m: (m.group(1) or "") + {"i": "1", "v": "5", "x": "10"}[m.group(2) or m.group(3)],
                            _PT_RE.sub("part ", folded(s)))
    found = (norm_key(w) for w in re.findall(r"[\w'’]+", text))
    return tuple(_ROMAN[half.group(1)] + half.group(2) if (half := _HALF_RE.fullmatch(w)) else _ONE_WORD.get(w, w)
                 for w in found if w)


def key(s: str) -> str:
    return "".join(words(s))


_SAFE_WORDS = frozenset(w for safe in _SAFE_VERSION_WORDS for w in words(safe))


def run(ws: tuple, k: str) -> Optional[tuple]:
    """(start, end) of the run of whole words that spells `k`, or None."""
    for i in range(len(ws)):
        spelt = ""
        for j in range(i, len(ws)):
            spelt += ws[j]
            if spelt == k:
                return i, j + 1
            if not k.startswith(spelt):
                break
    return None


def _without(ws: tuple, k: str) -> tuple:
    at = run(ws, k) if k else None
    return ws[:at[0]] + ws[at[1]:] if at else ws


def takes(text: str) -> Counter:
    """How often `text` (folded) says each word for another take."""
    said = Counter(m.group(1) or m.group(2) for m in _TAKE_RE.finditer(text))
    said.update(_ELSEWHERE_SAID[m.group(1)] for m in _ELSEWHERE_RE.finditer(text))
    if _ONE_NIGHT_RE.search(text):
        said[A_NIGHT] = 1
    return said


@lru_cache(maxsize=4096)
def _scripts(letters: str) -> frozenset:
    names = {unicodedata.name(ch, "?").split()[0] for ch in letters}
    return frozenset("CJK" if n.startswith(("HIRAGANA", "KATAKANA")) else n for n in names)


class _Bracket(NamedTuple):
    before: frozenset       # the words the title has said when it opens
    words: tuple
    place: frozenset        # the uploader's own words and the years included
    odd: tuple              # of these, what a catalog does not spend on the release recording itself
    takes: frozenset


class _Title(NamedTuple):
    text: str
    key: str
    words: tuple            # all of them
    listed: tuple           # (words, bracket or None) in order, the uploader's own left out
    brackets: tuple
    takes: Counter


@lru_cache(maxsize=16384)
def _read(title: str, ours: frozenset) -> _Title:
    """`ours` = the words of the track's own title that an uploader's word may
    be ("Music for 18 Musicians" keeps its "music")."""
    text = folded(title)
    text += ")" * (text.count("(") - text.count(")"))          # cut at YouTube's cap

    def spent(part: str) -> str:
        return _VIDEO_WORDS_RE.sub(lambda m: m.group(0) if ours.intersection(words(m.group(0))) else " ", part)

    listed, brackets, at = [], [], 0
    for m in _BRACKETS_RE.finditer(text):
        inner = spent(m.group(0)[1:-1])
        # Read as base.version_claims_same reads a catalog's suffix, by its
        # safe words: the direction that fails closed
        odd = []
        for w in words(inner.replace("original mix", "original")):
            if w in _CREDIT_WORDS:
                break
            if w not in _SAFE_WORDS and not w.isdigit():
                odd.append(w)
        b = _Bracket(frozenset(words(text[:m.start()])), words(inner), frozenset(words(m.group(0))), tuple(odd),
                     frozenset(takes(inner)))
        brackets.append(b)
        listed += [(words(spent(text[at:m.start()])), None), (b.words, b)]
        at = m.end()
    listed.append((words(spent(text[at:])), None))
    return _Title(text, key(title), words(title), tuple(listed), tuple(brackets), takes(text))


def _numbered(ws: tuple) -> dict:
    """What a title numbers: {the word before: its numbers}, "" for a number
    that stands by itself — "Suite no. 1, BWV 1007: I." is {suite: 1, bwv:
    1007, "": 1}."""
    out: dict = {}
    for i, w in enumerate(ws):
        if w[0].isdigit():
            named = [x for x in ws[max(0, i - 2):i] if not x[0].isdigit() and x not in _SMALL_WORDS]
            before = ws[i - 1] if i else ""
            what = "" if not named or before[0].isdigit() or before in _SMALL_WORDS else \
                named[0] if before == "no" else before
            out.setdefault(what, set()).add(w)
    return out


def _tonality(ws: tuple) -> Optional[tuple]:
    """("c", "sharp", "minor"), or None where a title states no key."""
    for i, w in enumerate(ws):
        if w in ("major", "minor"):
            return tuple(x for x in ws[max(0, i - 2):i + 1] if len(x) == 1 or x in _TELLING)
    return None


def _alike(a: tuple, b: tuple) -> bool:
    """Whether two titles are one, told differently: near spellings of each
    other word for word, or two tellings of a work's long title. Never where
    they differ in what tells two pieces of one work apart."""
    left, right = Counter(a) - Counter(b), Counter(b) - Counter(a)
    if not any(w.isdigit() or w in _TELLING or len(w) == 1 and w not in _SMALL_WORDS for w in (*left, *right)):
        ours, theirs = ([w for w in ws if w in only and w not in _SMALL_WORDS]
                        for ws, only in ((a, left), (b, right)))
        if (len(ours) == len(theirs) and SequenceMatcher(None, "".join(a), "".join(b)).ratio() >= _SAME_TITLE
                and all(SequenceMatcher(None, x, y).ratio() >= _SAME_WORD for x, y in zip(ours, theirs))):
            return True
    # "Suite no. 1, S. 1007: I. Prélude" is "Cello Suite No. 1 in G Major, BWV
    # 1007: I. Prélude": what each numbers agrees, and so does the key where
    # both state one
    mine, other = set(a) - _SMALL_WORDS, set(b) - _SMALL_WORDS
    if min(len(mine), len(other)) < _LONG_TITLE or len(mine & other) < _SHARED * min(len(mine), len(other)):
        return False
    said, told = _numbered(a), _numbered(b)
    shared = said.keys() & told.keys()
    keys = {k for k in (_tonality(a), _tonality(b)) if k}
    return (bool(shared) and all(said[w] <= told[w] or told[w] <= said[w] for w in shared) and len(keys) < 2
            and not ((left.keys() & _TELLING) - {"major", "minor"} and (right.keys() & _TELLING) - {"major", "minor"}))


@dataclass(frozen=True, eq=False)
class Asked:
    """A track as its listings are read against: built once, held to many."""
    query: TrackQuery
    words: tuple
    key: str
    gates: tuple                    # its artist's names, as keys
    known: frozenset                # every word the query says
    context: frozenset              # ... beside the title's own
    own_takes: Counter              # what its title and its artist's name say of a take,
    album_takes: frozenset          # and what its album is
    album_words: frozenset          # its title's, "'72" as "1972" too
    siblings: frozenset             # the other titles of its album, as keys
    twins: tuple                    # the lengths of its other tracks of this very title

    @classmethod
    def of(cls, query: TrackQuery, album_takes=None, siblings=frozenset(), twins=()) -> "Asked":
        names = (query.artist, *query.artist_alts, *query.performers)
        own = takes(folded(query.title))
        own.update(set().union(*(takes(folded(n)) for n in names)))

        def spelt(*of) -> frozenset:
            return frozenset(w for s in of for w in words(s))
        ws = words(query.title)
        of_album = frozenset(words(_TAKE_RE.sub(" ", folded(query.album)))) - _SMALL_WORDS
        of_album |= {century + w for w in of_album if len(w) == 2 and w.isdigit() for century in ("19", "20")}
        return cls(query, ws, "".join(ws), tuple(dict.fromkeys(g for g in map(key, names) if g)),
                   spelt(query.title, query.album, *names), spelt(query.album, *names), own,
                   frozenset(takes(folded(query.album)) if album_takes is None else album_takes),
                   of_album, siblings - {"".join(ws)}, tuple(twins))

    @property
    def evening(self) -> bool:
        return not self.album_takes.isdisjoint(EVENING)

    def read(self, title: str) -> _Title:
        ours = frozenset(self.words) if _VIDEO_WORDS_RE.search(folded(self.query.title)) else frozenset()
        return _read(title, ours)

    def _unnamed(self, ws: tuple) -> tuple:
        """`ws` without the artist's name, each of its spellings once."""
        for g in self.gates:
            ws = _without(ws, g)
        return ws

    def foreign_takes(self, title: str) -> set:
        """The words by which a title says it is another recording than ours:
        said oftener than we say them ("Live Forever (Live)")."""
        t = self.read(title)
        said = {take for take, n in t.takes.items() if take not in self.album_takes and n > self.own_takes[take]}
        by = _PERFORMED_BY_RE.search(t.text)
        if by and not key(by.group(1)).startswith(self.gates):
            said.add("performed by")
        return said

    def bracket(self, title: str) -> Optional[str]:
        """What a bracket after the work's name claims that nothing explains:
        "unexplained" — "(Scotch Mist)", "(by EarpJohn)" —, "elsewhere" for an
        evening that is not the album's ("(Live at Reading '92)" on MTV
        Unplugged), or None. A bracket in another script than the track's
        title is the title said again."""
        verdict, ours = None, _scripts("".join(ch for ch in self.key if ch.isalpha()) or "a")
        for b in self.read(title).brackets:
            odd = [w for w in b.odd if w not in self.known and w.isalpha() and not ours.isdisjoint(_scripts(w))]
            if not odd or not self.words or self.words[0] not in b.before:
                continue
            if not b.takes:
                return "unexplained"
            place = [w for w in odd if w not in _SMALL_WORDS and not takes(w)]
            if place and self.album_words.isdisjoint(b.place):
                verdict = "elsewhere"
        return verdict

    def names(self, title: str, channel: str, own: bool, off: Optional[float], asked_for: bool = True) -> int:
        """How a video's title names this track (ALONE … MUTE), or 0 for
        another piece. `channel` = its channel's name, which a label puts in
        its titles; `own` = the channel names the artist, so the title need
        not; `off` = how far its length is (base.length_offset); `asked_for` =
        the video answered this track's own search."""
        t = self.read(title)
        if not self.key:                    # "…": nothing to read, so the same signs
            return ALONE if own and folded(self.query.title).strip() in t.text else 0
        said = tuple(w for ws, b in t.listed if b is None or not self.known.issuperset(b.odd) for w in ws)
        guest = next((i for i, w in enumerate(said) if w in _GUEST_WORDS), len(said))
        # The artist's name is taken off first: a track named as the band is
        # ("Buena Vista Social Club") is in every title of theirs
        said, work = said[:guest], self._unnamed(said[:guest])
        if self.key in ("".join(said), "".join(work)):
            return ALONE
        if not (own or any(g in t.key for g in self.gates)):
            return 0
        if len(title) >= TITLE_CAP and t.key and self.key.startswith(t.key):
            return ALONE                    # ours, cut off at YouTube's cap
        near = off is not None and off <= 0.3
        theirs = self._unnamed(t.words)
        at = run(theirs, self.key)
        if at:
            # "August Twelve ii": a number after our title makes it another
            # piece — unless the length is ours to the second ("Pulses II" is
            # what a label calls the second "Pulses" of one album)
            follows = theirs[at[1]] if at[1] < len(theirs) else ""
            if follows.isdigit() and len(follows) < 3 and not (off is not None and off <= 0.1):
                return 0
            # A title that says more ("Sour Sour Times", "Free Ride") may be
            # another piece: the length must then be close
            told = self._unnamed(tuple(w for ws, b in t.listed if b is None for w in ws))
            more = _without(told, self.key) if run(told, self.key) else ()
            said_of_us = self.context | _SMALL_WORDS | _SAFE_WORDS | frozenset(words(channel))
            if not any(w.isalpha() and w not in said_of_us for w in more):
                return ALONE
            return AMONG if near and "".join(work) not in self.siblings else 0
        if "".join(work) in self.siblings:
            return 0                        # it names another track of this album
        if _UNSPACED_RE.search(self.query.title) and self.key in t.key:
            return AMONG
        letters, ours = ("".join(ch for w in ws for ch in w if ch.isalpha()) for ws in (work, self.words))
        if work and ours and (not letters or _scripts(letters).isdisjoint(_scripts(ours))):
            # A title with no word in it ("#3": Aphex Twin's own uploads of an
            # album that names no track), or one in another script than ours,
            # says nothing against ours. The length alone speaks, so it must
            # be close, and the video one that this track's own search returned.
            return MUTE if own and asked_for and near else 0
        # A composer's surname before his work ("Pärt: Fratres")
        surnames = frozenset(w for n in (self.query.artist, *self.query.artist_alts, *self.query.performers)
                             for w in words(n)) - frozenset(self.words)
        work = tuple(w for w in work if w not in surnames)
        head = words(_BRACKETS_RE.sub(" ", folded(self.query.title)))
        if work == head and not takes(folded(self.query.title)):
            return SPELT                    # "Karina" for "Karina (Domingo no Grajaú)"
        whole = self._unnamed(tuple(w for ws, _b in t.listed for w in ws))      # "He Heard My Cry (Pts. I & II)"
        return SPELT if _alike(self.words, work) or _alike(self.words, whole) else 0
