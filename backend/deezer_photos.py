"""Deezer artist photo lookup — the sole artist-image source.

Official public metadata API only (no auth, no audio): this module reads
artist images and has nothing to do with audio fetching or streaming.

Last.fm dropped artist images from its REST API in 2019, leaving only
fragile HTML scraping that rate-limits (and ultimately bans) the whole
IP — so that fallback was retired and we rely on Deezer alone. A
library-wide probe found Deezer covers 100% of artists that previously
had a resolved photo, so nothing was lost. Deezer's public JSON API
needs no key and returns clean artist images via `search/artist` →
`picture_xl` (1000x1000), with far more generous limits.

Deezer signals overload two ways: HTTP 429, or — more commonly — an
in-band `{"error": {"code": 4, ...}}` body served with HTTP 200 ("Quota
limit exceeded", code 4; "Service busy", code 700). Both surface as
RateLimitError so the caller enters its global cooldown rather than
hammering the API. Lookups run behind the shared throttle in
`routers/covers.py` — never call this in an unthrottled loop.

NAMESAKES. A name is not an identity: `search/artist?q=vangelis` returns
three artists called exactly "Vangelis", and the one Deezer ranks first
has a single album and 20 fans while the composer has 68 and 209k. Taking
the top hit therefore put a stranger's face on the artist page. So when
several exact-name candidates come back we ask for evidence instead of
trusting the ranking: the caller passes album titles it already knows,
and the candidate whose Deezer catalogue actually contains one of them
wins. Popularity only breaks a tie nothing else could — a prior, never
the argument; on a row of namesakes the caller wears no one it chose
(artist_photo, B-507). (Deezer's own advanced query `artist:"X" album:"Y"` is not
a shortcut here: it answers with other artists' COVERS of the album, so
it would trade a wrong namesake for an outright wrong artist.)

Names and titles compare by the one key for names across catalogs
(streaming.base.norm_key: case and accents folded, the letters and digits of
every script kept) — a name word by word, so "R.E.M." is no "Rem" — and a
name that key leaves empty ("!!!") by its own text (B-543, 2026-12-21). The key that kept a-z0-9 alone read every CJK, Cyrillic
or Greek name as the empty string: 巫娜 and 陈悦, whom Deezer's search for
巫娜 also answers, were namesakes, and 陈悦 won on followers. A search that
finds no namesake at all — the artist Deezer does not have, or our spelling
is not Deezer's ("Simon and Garfunkel") — is answered only by a candidate
whose catalogue holds an album he owns or heard (the phantom layer's alone
never chooses a stranger), bound as such, and never on a row of namesakes;
with none matching, by no one: a stranger's face is worse than a
namesake's, and a namesake's worse than none (the owner's "Initials, no
photo", B-507).

The evidence comes in tiers (B-484): the albums he OWNS decide first, those
he completed a listen of next, and the phantom layer's tracklists only break
a tie the first two leave or decide where nothing is his. A single count
over all of them let the band the phantom layer names most outscore the one
he owns: "Space" wore the Liverpool band's face over the French albums on
his shelf.

An identifier beats evidence (PHOTO-ID-1): MusicBrainz links an artist MBID
to its Deezer artist pages ("free streaming" URL relationships), and
`artist/{id}` answers that page's picture — `pick_linked`. The search and
its evidence are the fallback, for an MBID MusicBrainz links to no Deezer
page and an artist with no MBID (backend/artist_photo.py decides which).

A picture is kept as its address alone (B-328, 2026-12-21): Deezer's terms
(III.4) forbid "any local copy of any Content", photographs among it, so the
node keeps the MD5 its image store files the picture under (`picture`) and
the browser loads it from the CDN (`picture_url`) — the node holds no byte
of it.
"""

import logging
import re
import unicodedata
from typing import Optional, Sequence, Tuple

import httpx

from desktop import tls_trust
from photo_fetch import RateLimitError, TransientFetchError
from streaming.base import norm_key

logger = logging.getLogger(__name__)

_SEARCH_URL = "https://api.deezer.com/search/artist"
_ARTIST_URL = "https://api.deezer.com/artist/{}"
_ALBUMS_URL = "https://api.deezer.com/artist/{}/albums"

# A Deezer artist page as MusicBrainz's URL relationships name it, with or
# without a locale segment; group 1 is the artist id. The one rule for every
# Deezer URL a node keeps: the dump loader's filter (mb_dump_load), the web
# service's answers (mb_answers._put_artist) and the readers.
# (an id fits a bigint: MusicBrainz's free text never overflows the cast)
DEEZER_ARTIST_PAGE = r"^https?://(?:www\.)?deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?artist/([0-9]{1,18})/?$"
_DEEZER_ARTIST_PAGE = re.compile(DEEZER_ARTIST_PAGE, re.IGNORECASE)

_CANDIDATES = 5          # the search's answers to look at
_DISAMBIGUATE_MAX = 3    # ...of which this many are worth a catalogue request
_CATALOGUE_LIMIT = 100   # albums pulled per candidate (Vangelis alone has 68)

# Deezer error codes that mean "back off", not "no such artist".
_QUOTA_CODES = {4, 700}
# ...and the one that means exactly that: `artist/{id}` of an id it has not.
_NO_DATA = 800

# The silhouette Deezer serves for an artist with no picture: an empty id
# segment (`/images/artist//…`), or the MD5 of the empty string — the French
# Space's second page, 159967642, answers the latter; on the master's copy
# 71 artists wore it as their photo (2026-12-18).
_SILHOUETTE = re.compile(r"/images/artist/(?:d41d8cd98f00b204e9800998ecf8427e)?/")

# A picture's address as the API answers it — the CDN under either of its
# names, the MD5 its image store files it under, a size — and the one address
# the node hands the browser for it: the CDN's current name (the one image
# host the Web UI's Content-Security-Policy names, csp.py) at the size the
# API calls picture_xl, which every view of an artist shows.
_PICTURE = re.compile(r"https://(?:cdn-images|e-cdns-images)\.dzcdn\.net/images/artist/([0-9a-f]{32})/"
                      r"[0-9]{2,4}x[0-9]{2,4}-[0-9]{6}-[0-9]{1,3}-[0-9]-[0-9]\.jpg")
IMAGE_HOST = "https://cdn-images.dzcdn.net"
_PICTURE_URL = IMAGE_HOST + "/images/artist/{}/1000x1000-000000-80-0-0.jpg"


# What parts a name into words: anything not a letter or a digit of any script
_WORD_BREAK = re.compile(r"\W+|_")


def _name_key(name: str) -> str:
    """A name as namesakes are compared: each of its words by norm_key, its
    word boundaries kept ("R.E.M." is no namesake of "Rem", nor "M.I.A." of
    "Mia"); where that is empty, a name of marks alone ("!!!", "†††"), its
    own text, case folded and its whitespace collapsed. Never empty for a
    name: "" would be a namesake of every other such name."""
    words = (norm_key(w) for w in _WORD_BREAK.split(unicodedata.normalize("NFC", name or "")))
    return " ".join(w for w in words if w) or " ".join((name or "").casefold().split())


def _base(title: str) -> str:
    """The title without its edition baggage: both sides carry their own and
    it rarely agrees — ours says "Blade Runner (Esper Edition MK2)" where
    Deezer says "Blade Runner (Music From The Original Soundtrack)"."""
    return norm_key(re.sub(r"[\(\[].*?[\)\]]|\s[-–]\s.*$", " ", title or ""))


def _titles_match(ours: str, theirs: str) -> bool:
    a, b = norm_key(ours), norm_key(theirs)
    if not a or not b:
        return False
    if a == b:
        return True
    # One side annotated, the other bare ("Blade Runner" ⊂ "Blade Runner
    # (Esper Edition MK2)"), then both annotated differently.
    if len(a) >= 5 and len(b) >= 5 and (a in b or b in a):
        return True
    ba, bb = _base(ours), _base(theirs)
    return ba == bb and len(ba) >= 5


def deezer_artist_id(url) -> Optional[int]:
    """The artist id of a Deezer artist page's URL, or None for any other URL."""
    m = _DEEZER_ARTIST_PAGE.match(url) if isinstance(url, str) else None
    return int(m.group(1)) if m else None


class NoData(Exception):
    """Deezer has no such artist (`artist/{id}`'s code 800)."""


def _get(url: str, params: dict) -> dict:
    try:
        with httpx.Client(timeout=10.0, verify=tls_trust.context()) as client:
            resp = client.get(url, params=params)
    except httpx.HTTPError as e:
        raise TransientFetchError(str(e)) from e

    if resp.status_code == 429:
        raise RateLimitError("HTTP 429")
    if resp.status_code != 200:
        raise TransientFetchError(f"HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as e:
        raise TransientFetchError(f"bad JSON: {e}") from e

    err = payload.get("error")
    if err:
        code = err.get("code") if isinstance(err, dict) else None
        if code in _QUOTA_CODES:
            raise RateLimitError(f"deezer quota (code {code})")
        if code == _NO_DATA:
            raise NoData(url)
        raise TransientFetchError(f"deezer error: {err}")
    return payload


def picture(artist: dict) -> Optional[str]:
    """The MD5 of the artist's picture (its address's part a node keeps), or
    None for none, the silhouette, or an address of no shape Deezer's CDN
    answers with — the browser would be sent to a host it may not load."""
    pic = artist.get("picture_xl") or artist.get("picture_big") or ""
    if not pic or _SILHOUETTE.search(pic):
        return None
    m = _PICTURE.fullmatch(pic)
    if m is None:
        logger.warning("deezer artist id=%s: a picture address of no known shape: %r", artist.get("id"), pic)
        return None
    return m.group(1)


def picture_url(md5: str) -> str:
    """The address the browser loads a picture from."""
    return _PICTURE_URL.format(md5)


def _catalogue_overlap(artist_id, tiers: Sequence[Sequence[str]]) -> tuple:
    """How many of the albums we know this artist by are in their Deezer
    catalogue, per tier of evidence (owned, listened, the rest). A COUNT, not
    a flag: generic titles ("Greatest Hits", "Live") collide across artists,
    so one hit is weak evidence and several is strong — and the namesake that
    matches most is the one we mean. The catalogue is fetched once for all
    tiers."""
    try:
        data = _get(_ALBUMS_URL.format(artist_id), {"limit": _CATALOGUE_LIMIT}).get("data") or []
    except NoData:
        data = []                   # the search's own candidate, gone from its catalogue
    theirs = [a.get("title", "") for a in data]
    return tuple(sum(1 for ours in titles if any(_titles_match(ours, t) for t in theirs))
                 for titles in tiers)


def _pick(candidates: list, name: str, tiers: Sequence[Sequence[str]],
          weigh_lone: bool) -> Optional[Tuple[dict, bool]]:
    """The candidate our albums point at — the most owned matches, then the
    most listened, then the rest — the most-followed exact namesake
    otherwise; and whether the albums chose him. A lone exact namesake is
    weighed only when `weigh_lone`: otherwise the name alone chooses him.
    With no exact namesake only the albums he owns or heard choose, among
    the first the search answered, in its order — never the phantom layer's
    alone, and never for a caller that weighs a lone namesake (a row of
    namesakes, where a stranger is two steps from right): None where none
    matches or there is none to weigh."""
    key = _name_key(name)
    exact = [a for a in candidates if _name_key(a.get("name", "")) == key]
    if len(exact) == 1 and not weigh_lone:
        return exact[0], False
    if exact:
        weighed, evidence = sorted(exact, key=lambda a: a.get("nb_fan") or 0, reverse=True), tiers
    elif weigh_lone:
        logger.info("deezer search for %r: no namesake among %d, and a row of namesakes "
                    "wears no stranger — none", name, len(candidates))
        return None
    else:
        weighed, evidence = candidates, list(tiers[:2])

    if any(evidence):
        best, best_overlap = None, ()
        for cand in weighed[:_DISAMBIGUATE_MAX]:
            overlap = _catalogue_overlap(cand["id"], evidence)
            # Lexicographic: a tier decides only where the tiers above it tie
            if any(overlap) and overlap > best_overlap:
                best, best_overlap = cand, overlap
        if best is not None:
            logger.info("deezer search for %r: %d exact namesake(s) of %d — picked id=%s, "
                        "albums matching its catalogue (owned, listened, other) %s of %s",
                        name, len(exact), len(candidates), best["id"], best_overlap,
                        tuple(len(t) for t in evidence))
            return best, True
    if not exact:
        logger.info("deezer search for %r: no namesake among %d, and no album he owns "
                    "or heard chose one — none", name, len(candidates))
        return None
    logger.info("deezer namesakes for %r: %d exact — no catalogue evidence, "
                "picked id=%s on %s followers", name, len(exact),
                weighed[0]["id"], weighed[0].get("nb_fan"))
    return weighed[0], False


def search_pick(artist_name: str, tiers: Sequence[Sequence[str]] = (),
                weigh_lone: bool = False) -> Optional[Tuple[dict, bool]]:
    """The Deezer artist the name and our albums point at, and whether his
    catalogue's overlap with them chose him (not the name alone or his
    followers) — or None when the search finds no one, or no namesake and
    no candidate the albums choose.

    `tiers` are albums WE credit to this artist, in tiers of evidence — owned,
    listened, the rest (see the module docstring). Passing none is safe; it
    leaves popularity as the only tiebreak among namesakes, and a search with
    no namesake answered by no one. `weigh_lone`: the caller
    wears only what the albums choose (a row of namesakes, B-507), so a lone
    exact namesake's catalogue is read too — one request more.

    Raises RateLimitError on quota/429 and TransientFetchError on network
    errors so the caller backs off instead of marking the artist
    permanently photo-less.
    """
    if not artist_name or not artist_name.strip():
        return None
    name = artist_name.strip()
    try:
        data = _get(_SEARCH_URL, {"q": name, "limit": _CANDIDATES}).get("data") or []
    except NoData:
        return None
    if not data:
        return None
    return _pick(data, name, [list(t) for t in tiers], weigh_lone)


def artist(artist_id: int) -> dict:
    """`artist/{id}`'s answer. Raises NoData where Deezer has no such artist,
    else as `search_pick`."""
    return _get(_ARTIST_URL.format(artist_id), {})


def pick_linked(ids: Sequence[int]) -> Optional[dict]:
    """Of the Deezer artist pages MusicBrainz links one MBID to, the one whose
    picture it wears: a real picture first, then the most fans, then the lower
    id — the French Space's 159967712 (a picture, 2 883 fans) over its
    159967642 (the silhouette, 351). None when Deezer has none of them. One
    request a page; raises as `search_pick`."""
    found = []
    for i in sorted(set(ids)):
        try:
            found.append(artist(i))
        except NoData:
            logger.info("deezer: MusicBrainz links artist id=%s, which Deezer does not have", i)
    if not found:
        return None
    return min(found, key=lambda a: (picture(a) is None, -(a.get("nb_fan") or 0), int(a["id"])))
