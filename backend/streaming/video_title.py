"""What a video's title and its channel's name say of the recording it holds,
read against the track that is asked for. Pure text: no search, no length, no
other row of the album (youtube._Album weighs those).

One principle: **every word of a listing's title is accounted for, and so is
every word of the track's.** A word of the listing is the track's own; or its
artist's, its album's, its channel's name; or what an uploader and a catalog
write on any release ("Official Audio", "2011 Remaster"); or a credit's ("feat.
…"). A word left over names another piece, or another recording of this one, and
nobody has to have foreseen it: the ways to say "not this one" are without end,
the ways to say nothing are few.

How a title names the track, best first (`Reading.how`):

SAID    our title, whole and in order, and nothing else;
RETOLD  a work's long title in another catalog's words: the numbers, the key
        and the movement's name are ours;
NEARLY  ours but for a slip in one word, or with a part left out that names
        nothing: the album before it, "(Single Version)";
SILENT  no word to read against ours: "#3", or a title in another script.

What the last two say is not enough by itself, so the caller holds their
length closer, and a silent one to what the whole album says.

A **take** ("live", "remix") is the one kind of word that a channel's name or
the album's does not explain wherever it stands: *Live Through This* is a
studio album."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from functools import cached_property, lru_cache
from typing import Iterator, NamedTuple, Optional

from .base import _SAFE_VERSION_WORDS, TrackQuery, norm_key

SAID, RETOLD, NEARLY, SILENT, ANOTHER = 4, 3, 2, 1, 0

# ---- one spelling for the ways catalogs write one word -----------------------

# Letters no decomposition folds, as catalogs without them write the name
_PLAIN_LETTERS = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ð": "d", "þ": "th", "æ": "ae", "œ": "oe", "ı": "i"})
_ROMAN = {f"{'x' * tens}{ones}": str(10 * tens + n) for tens in range(4)
          for n, ones in enumerate(("", "i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix")) if tens or n}
_COUNTED = {w: str(n) for n, w in enumerate("one two three four five six seven eight nine ten".split(), 1)}
# Alone, a letter or a word is a number only after the word that numbers it, or
# a letter before the stop of a movement's number: "Part I", "Pt. Two", "I.
# Allegro" — not "I Am", not "One More Time"
_NUMBERED_RE = re.compile(r"\b(parts?|pts?|section|movement|vol|volume)\.?\s*"
                          rf"([ivx]|\d+|{'|'.join(_COUNTED)})\b|\b([ivx])(?=\.\s)")
_HALF_RE = re.compile(r"(ii|iii|vii|viii)([a-d])")                  # "Section IIIA"
_ONE_WORD = {**{r: n for r, n in _ROMAN.items() if len(r) > 1},
             "parts": "part", "pt": "part", "pts": "part", "vol": "volume", "nr": "no", "moll": "minor", "dur": "major",
             "n": "and",
             "remixes": "remix", "remixed": "remix", "instrumentals": "instrumental", "demos": "demo",
             "sessions": "session", "covers": "cover"}
# ... and for a performance, in the languages artists title their own uploads
# in: an album is known for a concert by them
_PHRASES = {"original mix": "version", "audio only": "audio",
            **dict.fromkeys(("en vivo", "ao vivo", "dal vivo", "en public", "en concert", "наживо", "вживую", "концерт"),
                            "live")}
_PHRASES_RE = re.compile(rf"\b(?:{'|'.join(_PHRASES)})\b")

# What names another recording of the same music. An album may be a concert as a
# whole, or the same songs made over; somebody else's playing is no album of ours
EVENING = frozenset(("live", "concert", "unplugged", "acoustic", "session"))
MADE_OVER = frozenset(("remix", "instrumental", "demo"))
TAKES = EVENING | MADE_OVER | {"cover", "tribute", "karaoke"}

_SHARP_RE = re.compile(r"(?<!\w)([a-g])[#♯](?!\w)")


def _an_accent(ch: str) -> bool:
    """A mark a catalog may drop: "é", a Hebrew or an Arabic point, a mark of
    writing direction — not one that makes another letter ("ガ" and "カ") or is
    the word's vowel ("दिल")."""
    return unicodedata.combining(ch) >= 200 or 10 <= unicodedata.combining(ch) <= 35 or unicodedata.category(ch) == "Cf"


@lru_cache(maxsize=16384)
def folded(s: str) -> str:
    bare = "".join(ch for ch in unicodedata.normalize("NFD", s or "") if not _an_accent(ch))
    text = unicodedata.normalize("NFKC", bare).casefold().translate(_PLAIN_LETTERS).replace("&", " and ")
    text = _SHARP_RE.sub(r"\1 sharp", text)
    return _PHRASES_RE.sub(lambda m: _PHRASES[m.group(0)], text)


def _number(m: re.Match) -> str:
    if m.group(3):
        return _ROMAN[m.group(3)]
    return f"{m.group(1)} {_ROMAN.get(m.group(2)) or _COUNTED.get(m.group(2)) or m.group(2)}"


@lru_cache(maxsize=32768)
def words(s: str) -> tuple:
    """The words of a title or a name, as every catalog's spelling of it gives
    them: "&" and "'n'" are "and", "Pt. II" and "Part Two" are "part 2"."""
    text = _NUMBERED_RE.sub(_number, folded(s)).replace("'", "").replace("’", "")
    text = "".join(ch if ch.isalnum() or unicodedata.category(ch)[0] == "M" else " " for ch in text)
    return tuple(_ROMAN[half.group(1)] + half.group(2) if (half := _HALF_RE.fullmatch(w)) else _ONE_WORD.get(w, w)
                 for w in text.split())


def key(s: str) -> str:
    return "".join(words(s))


def runs(ws: tuple, k: str) -> Iterator[tuple]:
    """(start, end) of each run of whole words that spells `k`: "Movement 1"
    is not in "Movement 10", "Black Bird" is "Blackbird"."""
    for i in range(len(ws)):
        spelt = ""
        for j in range(i, len(ws)):
            spelt += ws[j]
            if spelt == k:
                yield i, j + 1
                break
            if not k.startswith(spelt):
                break


def _scripts(text: str) -> frozenset:
    if text.isascii():
        return frozenset(("LATIN",)) if any(map(str.isalpha, text)) else frozenset()
    names = {unicodedata.name(ch, "?").split()[0] for ch in text if ch.isalpha()}
    return frozenset("CJK" if n.startswith(("HIRAGANA", "KATAKANA")) else n for n in names)


# ---- a title, and the words of it that say something --------------------------

_SMALL_WORDS = frozenset(("a", "and", "at", "by", "for", "from", "in", "of", "on", "the", "to", "with"))
_UPLOADERS = frozenset("official oficial officiel audio video clip music lyric lyrics visualizer visualiser hd hq "
                       "studio vinyl rip".split())
# A catalog's safe words, but for two that in a video's title are the language
# sung and an earlier recording
_ANY_RELEASES = _SMALL_WORDS | _UPLOADERS | (
    {w for safe in _SAFE_VERSION_WORDS for w in words(safe)} - {"japanese", "original"})
_YEAR_OR_PICTURE_RE = re.compile(r"(?:19|20)\d\d|[248]k|\d{3,4}p|\d\d(?:fps|bit)|\d+khz")
_CREDIT_WORDS = frozenset(("feat", "ft", "featuring", "prod", "produced"))
_DASH_RE = re.compile(r"\s*[-–—]+\s+|\s+[-–—]+|\s/+\s")
# Brackets, quotes, dashes and colons part a title
_PARTS_RE = re.compile(rf"[()\[\]{{}}【】「」『』\"“”«»*|]|{_DASH_RE.pattern}|:\s")


class _Title(NamedTuple):
    words: tuple            # without the names a credit brings
    parts: tuple            # (start, end) of each part
    odd: tuple              # the places of the words that are not on any release
    scripts: frozenset      # what each of these is written in; no script for a number
    key: str
    credits: bool


@lru_cache(maxsize=16384)
def _read(title: str) -> _Title:
    ws, parts, odd, credits = [], [], [], False
    for part in _PARTS_RE.split(folded(title)):
        start, credit = len(ws), False
        for w in words(part):
            credit = (credit or w in _CREDIT_WORDS) and w not in TAKES and not w.isdigit()
            if credit:
                credits = True
                continue
            if w not in _ANY_RELEASES and not _YEAR_OR_PICTURE_RE.fullmatch(w):
                odd.append(len(ws))
            ws.append(w)
        if len(ws) > start:
            parts.append((start, len(ws)))
    return _Title(tuple(ws), tuple(parts), tuple(odd), frozenset(_scripts(ws[i]) for i in odd), "".join(ws),
                  credits)


def title_key(title: str) -> str:
    """A title as a key, a guest it brings left out."""
    return _read(title).key


def credits(title: str) -> bool:
    """Whether a title brings a guest: "Harbour (feat. Guest)"."""
    return _read(title).credits


# ---- two tellings of one title -------------------------------------------------

_SAME_WORD = 0.7                # "Lacker" and "Laker"
# From how many words a title is a work's, which every catalog words its own
# way, and how much of the shorter wording the longer one holds
_LONG_TITLE, _SHARED = 5, 0.7


def _a_slip(ours: str, theirs: str) -> bool:
    """Whether one word is the other misspelt. A slip is made inside a word:
    its first letter or its ending makes another ("He's" and "She's", "Angel"
    and "Angels")."""
    return (ours[0] == theirs[0] and not ours.startswith(theirs) and not theirs.startswith(ours)
            and (ours + theirs).isalpha() and SequenceMatcher(None, ours, theirs).ratio() >= _SAME_WORD)


class _Work(NamedTuple):
    """What no catalog words its own way in a work's long title."""
    words: frozenset
    numbered: dict          # {the word before: its numbers}, "" for a number that stands by itself
    tonality: frozenset     # {"c", "sharp", "minor"}
    movement: tuple         # the words after the last colon: "I. Adagio"


@lru_cache(maxsize=16384)
def _work(title: str) -> _Work:
    """"Suite no. 1, BWV 1007: I. Prélude" numbers {suite: 1, bwv: 1007, "": 1}."""
    t = _read(title)
    numbered: dict = {}
    tonality: set = set()
    for start, end in t.parts:
        for i in range(start, end):
            w = t.words[i]
            if w[0].isdigit():
                back = i - (2 if i > start and t.words[i - 1] == "no" else 1)
                named = t.words[back] if back >= start else ""
                numbered.setdefault("" if named[:1].isdigit() or named in _SMALL_WORDS else named, set()).add(w)
            elif w in ("major", "minor") and not tonality:
                tonality = {x for x in t.words[max(start, i - 2):i + 1] if len(x) == 1 or x in ("sharp", "flat", w)}
    _, colon, movement = folded(title).rpartition(": ")
    return _Work(frozenset(t.words[i] for i in t.odd), numbered, frozenset(tonality),
                 tuple(w for w in words(movement) if colon and w.isalpha() and w not in _ANY_RELEASES))


def _one_work(ours: str, theirs: str) -> bool:
    """Whether two long titles are one work's: "Suite no. 1, S. 1007: I.
    Prélude" is "Cello Suite No. 1 in G Major, BWV 1007: I. Prélude"."""
    a, b = _work(ours), _work(theirs)
    shorter = min(len(a.words), len(b.words))
    if shorter < _LONG_TITLE or len(a.words & b.words) < _SHARED * shorter:
        return False
    if a.tonality and b.tonality and a.tonality != b.tonality or a.numbered.keys().isdisjoint(b.numbered):
        return False
    for w, ns in a.numbered.items():
        if w in b.numbered:
            if not (ns <= b.numbered[w] or b.numbered[w] <= ns):
                return False
        # "Prelude no. 1" and "Fugue no. 1": one number of two words, neither the other's
        elif len(w) > 1 and w not in b.words and any(
                len(x) > 1 and x not in a.words and ns & ms for x, ms in b.numbered.items()):
            return False
    there = b.movement or b.words
    return all(any(x.startswith(w) or _a_slip(w, x) for x in there) for w in a.movement)


# ---- whose it is, and what it is from -------------------------------------------

# What an artist or YouTube writes after the name of a page: "Band - Topic", "BandVEVO"
_PAGE_RE = re.compile(r"(?:topic|vevo|official|channel|music|tv)+$")
_TOPIC_RE = re.compile(r"(.*?)\s*-\s*topic\s*")
_HUMP_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_JOINT_RE = re.compile(r"[,;(]|\band\b")
_SIGN_RE = re.compile(r"\[([^\[\]]*)\]|\|([^|\[(]*)")
PAGE, CARRIES, NOBODYS = 2, 1, 0
# Credits that name nobody, as keys
_NOBODY = frozenset(("variousartists", "various", "unknown", "unknownartist"))


def _naming(t: _Title, names: tuple, their_words: frozenset) -> list:
    """The (start, end) of each thing in a title that is a name: a run of words
    that spells one whole, or a part of the title in the name's words alone."""
    found = [at for n in names if n in t.key for at in runs(t.words, n)]
    for a, b in t.parts:
        odd = [t.words[i] for i in t.odd if a <= i < b]
        if odd and their_words.issuperset(odd):
            found.append((a, b))
    return found


class _Heard:
    """A title as a channel's listing of it is heard in one context."""

    def __init__(self, context: "Context", title: str, channel: str):
        self.context, self.text, self.channel = context, title, channel
        self.title = t = _read(title)
        # A name of one word may be a word of any title ("Love Forever" is no
        # "Forever" of Love's): it is a name in a part of its own
        whose = _naming(t, tuple(n for n in context.names if n not in context.words), context.words)
        # A label signs its uploads in square brackets or after a bar: "Harbour [Label One]"
        label = key(channel)
        if label.isalpha() and any(key(m.group(1) or m.group(2)) == label for m in _SIGN_RE.finditer(folded(title))):
            whose += runs(t.words, label)
        # The places of the odd words that neither explains
        self.spare = tuple(i for i in t.odd if t.words[i] in TAKES or not any(a <= i < b for a, b in whose))
        self.says_a_take = any(t.words[i] in TAKES for i in self.spare)

    @cached_property
    def album(self) -> list:
        """The (start, end) of each thing that names the album."""
        return _naming(self.title, (self.context.album,), self.context.album_words - TAKES)

    @cached_property
    def players(self) -> tuple:
        """The (start, end) of who plays, where that stands before the first
        dash: "Band, Guest & Orchestra", "大貫妙子 (Taeko Onuki)" — and on the
        artist's own page whatever he calls himself, "Band Trio"."""
        names, head = self.context.names, _DASH_RE.split(folded(self.text), maxsplit=1)[0]
        his = "(" not in head and self.context.owner(self.channel) == PAGE and any(
            at[0] == 0 for n in names for at in runs(words(head), n))
        for joint in _JOINT_RE.finditer(head):
            name, more = head[:joint.start()], head[joint.end():]
            his = his or key(name) in names and (joint.group() != "(" or _scripts(name).isdisjoint(_scripts(more)))
        return (0, len(_read(head).words)) if his else (0, 0)

    def takes(self, ours: Counter, but: list = ()) -> frozenset:
        """The takes it says oftener than our title does ("Live Forever
        (Live)"), but for those in the name it opens with (a band may be called
        Live) and what stands in `but`."""
        if not self.says_a_take:
            return frozenset()
        t = self.title
        names = [*but, *(at for n in self.context.names for at in runs(t.words, n) if at[0] == 0)]
        return frozenset(Counter(t.words[i] for i in t.odd if t.words[i] in TAKES and not any(
            a <= i < b for a, b in names)) - ours)


class Context:
    """Whose tracks these are and what album they are from, as the words of a
    listing that say so. One for all the tracks of one credit and album."""

    def __init__(self, query: TrackQuery):
        names = [n for n in (query.artist, *query.artist_alts, *query.performers) if n and key(n) not in _NOBODY]
        self.names = tuple(dict.fromkeys(k for n in names for k in (key(n), norm_key(n)) if k))
        self.players = tuple(k for p in query.performers if (k := key(p)))
        self.words = frozenset(w for n in names for w in words(n))
        self.album, of_album = key(query.album), frozenset(words(query.album)) - _SMALL_WORDS
        self.album_takes = of_album & TAKES
        self.album_words = of_album | {c + w for w in of_album if w.isdigit() and len(w) == 2 for c in ("19", "20")}
        self._heard: dict = {}
        self._owners: dict = {}

    def owner(self, channel: str, names: Optional[tuple] = None) -> int:
        """Whose channel it is: PAGE, the artist's own, his name and nothing
        else; CARRIES, one with the name in it in whole words, and no word that
        it plays him over ("Band Karaoke"); NOBODYS. The channel is the artist
        gate, not the title: a cover names the original artist in its title."""
        names = self.names if names is None else names
        if (channel, names) not in self._owners:
            ws = words(_HUMP_RE.sub(" ", channel))
            topic = _topic(channel)
            if "".join(ws) in names or _PAGE_RE.sub("", "".join(ws)) in names:
                owner = PAGE
            elif topic is not None:             # a page of YouTube's own is one credit's
                owner = CARRIES if any(key(n) in names for n in _JOINT_RE.split(topic)) else NOBODYS
            else:
                owner = CARRIES if any(any(runs(ws, n)) for n in names) and not self.plays_over(channel) else NOBODYS
            self._owners[channel, names] = owner
        return self._owners[channel, names]

    def plays_over(self, channel: str) -> bool:
        """Whether a channel is by its name for takes: "Karaoke Nights"."""
        return not TAKES.isdisjoint(set(words(_HUMP_RE.sub(" ", channel))) - self.words)

    def of_another(self, title: str, channel: str) -> bool:
        """Whether a listing is somebody else's playing: on YouTube's page of
        an artist the credit does not name — his reading of the album, title
        for title (Erik Hall's Music for 18 Musicians) — or a title that names
        nobody on a channel that shares no word with our artist. A name in
        another script than ours says nothing: 大貫妙子 is "Taeko Ohnuki -
        Topic"."""
        topic = _topic(channel)
        name = words(channel if topic is None else topic)
        if not name or not "".join(name).isascii() or not self.names or not self.names[0].isascii():
            return False
        if topic is None:
            said = _read(title)
            return self.words.isdisjoint(name) and not any(any(runs(said.words, n)) for n in self.names)
        return not any(any(runs(name, n)) for n in self.names) and not self.words.issuperset(name)

    def hear(self, title: str, channel: str) -> _Heard:
        at = (title, channel)
        if at not in self._heard:
            self._heard[at] = _Heard(self, title, channel)
        return self._heard[at]


def _topic(channel: str) -> Optional[str]:
    """The artist YouTube made the page for ("<Artist> - Topic"), "" where it
    names none ("Release - Topic"), or None on any other channel."""
    m = _TOPIC_RE.fullmatch(folded(channel))
    return m and m.group(1).removeprefix("release")


# ---- a track, and a listing read against it --------------------------------------

class Reading(NamedTuple):
    how: int
    takes: frozenset = frozenset()          # the takes it says and the track's title does not
    named: frozenset = frozenset()          # ... of these, those said only as the album's name
    elsewhere: bool = False                 # it says a place or a day, in none of the album's words


NO = Reading(ANOTHER)


class Track:
    """A track as listings are read against it: built once, held to many."""

    def __init__(self, query: TrackQuery, context: Context, titles: frozenset = frozenset(), number: int = 0):
        """`titles` = the titles of its album, as keys; `number` = which of its
        album's tracks of this very title it is, 0 for the only one."""
        self.query, self.context, self.number = query, context, number
        t = _read(query.title)
        self.key, self.siblings = t.key, titles - {t.key, ""}
        # A part with no odd word names nothing: "(Mono Master)"
        kept = [i for n, (a, b) in enumerate(t.parts) if not n or any(a <= i < b for i in t.odd) for i in range(a, b)]
        self.words = Counter(t.words[i] for i in kept if t.words[i] not in _SMALL_WORDS)
        self.takes = Counter(w for w in t.words if w in TAKES)
        # The album's name before ours, which a listing may leave out: "Promises: Movement 1"
        parts = [{t.words[i] for i in range(a, b)} for a, b in t.parts]
        of_album = [part for part in parts if part <= context.album_words]
        self.may_go = set().union(*of_album) if len(of_album) < len(parts) else set()
        self.script = _scripts(self.key)

    def against(self, title: str, channel: str) -> Reading:
        """How a listing's title names this track, and what else it says."""
        t = _read(title)
        ours = list(runs(t.words, self.key)) if self.key and self.key in t.key else []
        foreign = not ours and self.words.keys().isdisjoint(t.words)
        if foreign and self.key and not (self.script and any(map(self.script.isdisjoint, t.scripts))):
            return NO                           # every word of it is one we could read, and none is ours
        h = self.context.hear(title, channel)
        if not self.key:                        # "?": nothing to read, so the same signs and no word
            return Reading(SAID) if not h.spare and folded(self.query.title).strip() in folded(title) else NO
        if foreign and not (h.spare and all(self.script.isdisjoint(_scripts(t.words[i])) for i in h.spare)):
            return NO
        said = h.takes(self.takes)
        found = Reading(SILENT if foreign else SAID, said, said - h.takes(self.takes, h.album) if said else said)
        for start, end in ours:
            aside = {i for a, b in (*h.album, h.players) if b <= start or end <= a for i in range(a, b)}
            numbered = self._numbered(t, start)
            more = [i for i in h.spare if not start <= i < end and i not in aside and t.words[i] not in TAKES
                    and not (numbered is False and i == start - 1)
                    and not (i == end and t.words[i] == str(self.number))]
            if numbered or more and EVENING.isdisjoint(said):
                continue
            if self._a_siblings(t, [*range(start, end), *more]):
                return NO
            return found._replace(elsewhere=bool(more) and self.context.album_words.isdisjoint(
                w for i, w in enumerate(t.words) if not start <= i < end))
        if foreign:
            return NO if self._a_siblings(t, h.spare) else found
        more = [i for i in h.spare if t.words[i] not in TAKES and not any(a <= i < b for a, b in h.album)]
        how = RETOLD if _one_work(self.query.title, title) and not self._adds_a_part(t, more) else \
            NEARLY if not ours and self._nearly(t, [t.words[i] for i in more]) else ANOTHER
        return found._replace(how=how) if how and not self._a_siblings(t, more) else NO

    def _a_siblings(self, t: _Title, said: list) -> bool:
        """Whether what a title says is another track of this album: "Harbour
        (Night Mix)" is that track and not "Harbour", where the album has both."""
        return any(all(a <= i < b for i in said) for k in self.siblings if k in t.key for a, b in runs(t.words, k))

    @staticmethod
    def _numbered(t: _Title, start: int) -> Optional[bool]:
        """What a number just before our title is: the uploader's count (False,
        "03 Harbour", "3 - Harbour"), or a word of another title (True, "7
        Seconds", "2000 Years"); None where there is none."""
        i = start - 1
        if i < 0 or not t.words[i].isdigit():
            return None
        return t.words[i][0] != "0" and any(a <= i and start < b for a, b in t.parts)

    def _adds_a_part(self, t: _Title, more: list) -> bool:
        """Whether a work's title goes on past our last word in a part of its
        own: "… I. Prélude (Arr. for Guitar)"."""
        last = max(i for i, w in enumerate(t.words) if w in self.words)
        end = next(b for a, b in t.parts if a <= last < b)
        return any(i >= end for i in more)

    def _nearly(self, t: _Title, more: list) -> bool:
        gone = [w for w in self.words if w not in t.words and w not in self.may_go]
        if len(gone) > 1:
            return False
        less = list((self.words - Counter(t.words)).elements())
        more = list((Counter(more) - self.words).elements())
        if not more:
            return self.may_go.issuperset(less)
        return len(more) == len(less) == 1 and _a_slip(less[0], more[0])


def one_title(a: str, b: str, artist: str) -> bool:
    """Whether either of two titles of `artist`'s can be read as the other's: a
    take or a slip apart, a part left out, or in a script that says nothing of
    the other. "Harbour Nine ii" is another title than "Harbour Nine"."""
    return any(Track(q, Context(q)).against(theirs, artist).how != ANOTHER
               for ours, theirs in ((a, b), (b, a)) for q in (TrackQuery(artist=artist, title=ours),))
