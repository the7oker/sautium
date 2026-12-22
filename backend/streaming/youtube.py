"""YouTube provider — ships in core (yt-dlp on non-DRM content is a ToS matter,
not §1201 anti-circumvention; it survived the 2020 RIAA takedown). DRM
providers are NOT bundled — they live as external BYO modules.

HQPlayer doesn't decode AAC/m4a (tested), so we transcode YouTube's m4a/opus
source to FLAC via yt-dlp's built-in ffmpeg pass (``-x --audio-format flac``) —
lossless of the lossy source, and HQPlayer's native format.

yt-dlp runs as upstream's own self-contained build of its latest stable
release (streaming/ytdlp_release.py: checked against yt-dlp's release key,
unpacked into the node's cache, refreshed daily and on a stale-build
failure), a child process — a wedged extraction dies on the timeout instead
of hanging the single fetch worker — with none of the node's credentials in
its environment, no configuration file and no plugin of anyone's read. It is
the folder ("onedir") build, which starts without unpacking itself: the
Windows onefile exe once used here unpacked into %TEMP% on every run, 0.95 s
before its first line of Python.

yt-dlp is a moving target by design: YouTube changes its side every few
weeks, and the stable channel trails the breakage by days at times (upstream
says so; the 2026-08 android_vr 403 hit stable only). Every runtime ships deno
— the sandboxed JS runtime yt-dlp solves YouTube's player challenges in.
Without a runtime yt-dlp falls back to a deprecated, runtime-less extraction
path that is exactly what breaks when YouTube moves."""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from dataclasses import replace
from difflib import SequenceMatcher

from . import ytdlp_release
from .base import (FetchCancelled, FetchedAudio, ProviderError, ProviderManifest,
                   ProviderUnavailable, Refused, ResolvedSource, StreamProvider, TrackQuery,
                   attested_lengths, fetching, fits_length, length_offset, norm_key,
                   version_claims_same)

logger = logging.getLogger(__name__)


# A download that dies on the signed URL — the failure shape of a yt-dlp that
# has fallen behind YouTube. Deliberately narrow: "video unavailable", geo
# blocks and no-match errors say something about the TRACK, not about us.
_STALE_BUILD_RE = re.compile(r"HTTP Error 403|nsig|signature", re.I)


# ---- a video's title, read as words -------------------------------------
# A title is compared word by word, never as one run of letters: "Movement 1"
# is in "Movement 10", "On" in "Long Distance". "&" is "and" and "Pt. II" is
# "part 2": the ways catalogs and uploaders write one name.
_NUMERALS = {"ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9",
             "xi": "11", "xii": "12", "xiii": "13", "xiv": "14"}
# Alone, a letter is a numeral only after the word that numbers it
_NUMBERED_RE = re.compile(r"\b(parts?|pts?|section|movement|mvt|vol|volume)\b\.?\s*([ivx])\b")
_PT_RE = re.compile(r"\bpts?\.?\s*(?=\d|[ivx]+\b)")
# A bracket inside a word is the word's own: "Wind(terlude)"
_BRACKETS_RE = re.compile(r"(?<!\S)(?:\((?:[^()]|\([^()]*\))*\)|\[[^\[\]]*\]|\{[^{}]*\}|【[^【】]*】)")
_SMALL_WORDS = frozenset(("a", "and", "at", "by", "from", "in", "of", "on", "the", "with"))
# Scripts written without spaces have no word to align on
_UNSPACED_RE = re.compile("[\u3040-\u30ff\u3400-\u9fff\u0e00-\u0e7f]")

# What an uploader adds to a title that says nothing of the recording
_VIDEO_WORDS_RE = re.compile(
    r"\b(official|audio|video|music|lyrics?|(\w+ ){0,2}visuali[sz]er|hd|hq|4k|full song|studio|recording|vinyl|"
    r"sub|subs|subtitulad[ao]s?|espanol|letras?|legendado|traduccion|traducao|(19|20)\d\d)\b")

# What says the video is ANOTHER recording of the work, whoever's channel
# holds it: an artist's own channel carries concerts and sessions beside the
# albums, at nearly the albums' lengths. Read against what the query itself
# says (a live album's track is "live" on both sides).
_OTHER_TAKE_RE = re.compile(
    r"\b(live|concert|sessions?|bbc|kexp|from the basement|tiny desk|perform(?:ing|s|ed)|rehearsal|unplugged|acoustic|"
    r"covers?|karaoke|tribute|remake|remix(?:es|ed)?|(?<!original )mix|dub|re-?edit(?:ed)?|rework|instrumentals?|acapella|a cappella|solo|"
    r"demos?|backing tracks?|reaction|tutorial|lesson|transcription|tabs?|"
    r"slowed|sped|reverb|nightcore|\d{3} ?hz)\b")
# ... as a day does, or a place: "Battery (Uncasville, CT - November 19, 2026)"
_ONE_NIGHT_RE = re.compile(
    r"\b(19|20)\d\d-\d\d-\d\d\b|\b\d{1,2}[./ ]\d{1,2}[./ ](19|20)?\d\d\b|"
    r"\b\d{1,2} [^\W\d]{3,10} (19|20)\d\d\b|\b[^\W\d]{3,10}\.? \d{1,2}(st|nd|rd|th)?, (19|20)\d\d\b|\s@\s")

# Of these, what names an evening: an album may be one
_EVENING = frozenset(("live", "concert", "unplugged", "acoustic", "session", "sessions", "a day"))

# How alike two spellings of one title are ("Lacker Boo" / "Laker Boo",
# "Cler Achel" / "Cher Achel"). Their numbers must agree whatever the rest
# says: "Part 4" and "Part 5" are more alike than that.
_SAME_SPELLING = 0.85


def _folded(s: str) -> str:
    bare = "".join(ch for ch in unicodedata.normalize("NFD", s or "") if not unicodedata.combining(ch))
    return unicodedata.normalize("NFKC", bare).casefold().replace("&", " and ")


def _words(s: str) -> list:
    text = _NUMBERED_RE.sub(
        lambda m: m.group(1) + " " + {"i": "1", "v": "5", "x": "10"}[m.group(2)],
        _PT_RE.sub("part ", _folded(s)))
    words = (norm_key(w) for w in re.findall(r"[\w'’]+", text))
    return [_NUMERALS.get(w, w) for w in words if w]


def _key(s: str) -> str:
    return "".join(_words(s))


def _run(words: list, key: str):
    """(start, end) of the run of whole words that spells `key`, or None."""
    for i in range(len(words)):
        run = ""
        for j in range(i, len(words)):
            run += words[j]
            if run == key:
                return i, j + 1
            if not key.startswith(run):
                break
    return None


def _numbers(words: list) -> list:
    return sorted(w for w in words if w.isdigit())


def _said(*names) -> str:
    return _folded(" ".join(names))


def _takes(text: str) -> set:
    """The words of `text` (folded) that name another take, a day among them."""
    said = {m.group(1) for m in _OTHER_TAKE_RE.finditer(text)}
    return said | {"a day"} if _ONE_NIGHT_RE.search(text) else said


def _another_take(query: TrackQuery, title: str) -> bool:
    """Whether a video's title says it is another recording: a word for
    another take, or a day, that the query does not say itself."""
    said = _takes(_folded(title))
    return bool(said) and not said <= _takes(
        _said(query.title, query.album, query.artist, *query.artist_alts, *query.performers))


def _unexplained(query: TrackQuery, title: str) -> bool:
    """Whether a bracket after the work's name claims what nothing explains —
    "(Scotch Mist)", "(St. Goarshausen 1989)", "(by EarpJohn)". Read as
    version_claims_same reads a catalog's suffix, by its safe words: the
    direction that fails closed. A bracket in another script is the title
    said again; one naming the take the album itself is must name no other
    evening of it: "(Live at Reading '92)" is not MTV Unplugged's."""
    text = _folded(title)
    text += ")" * (text.count("(") - text.count(")"))       # cut at YouTube's cap
    known = _words(_said(query.title, query.album, query.artist, *query.artist_alts, *query.performers))
    head, album = _words(query.title)[:1], set(_words(_OTHER_TAKE_RE.sub(" ", _folded(query.album)))) - _SMALL_WORDS
    for m in _BRACKETS_RE.finditer(text):
        if not set(head) & set(_words(text[:m.start()])):
            continue
        claim = _VIDEO_WORDS_RE.sub(" ", m.group(0)[1:-1])
        if _takes(claim):                                   # none but the album's own: _another_take
            if album & set(_words(claim)):
                continue
            claim, known = _OTHER_TAKE_RE.sub(" ", claim), []
        if (re.search("[a-z]", "".join(w for w in _words(claim) if w not in known))
                and not version_claims_same(claim, " ".join(known))):
            return True
    return False


def _listed_words(query: TrackQuery, title: str) -> list:
    """The words of a video's title without the uploader's own, a guest's
    credit and a version suffix that can still be this recording."""
    ours = set(_words(query.title))                 # "Music for 18 Musicians" keeps its "music"
    text = _VIDEO_WORDS_RE.sub(
        lambda m: m.group(0) if ours.intersection(_words(m.group(0))) else " ", _folded(title))
    text = _BRACKETS_RE.sub(
        lambda m: " " if version_claims_same(m.group(0)[1:-1], query.title) else m.group(0), text)
    return _words(re.split(r"\b(?:feat|ft|featuring)\b", text)[0])


def _unnamed(words: list, gates: list) -> list:
    """`words` without the artist's name, each of its spellings once."""
    for g in gates:
        at = _run(words, g)
        if at:
            words = words[:at[0]] + words[at[1]:]
    return words


# The line yt-dlp writes for each step of a download (--progress-template),
# read for the fetch's progress: downloaded, total, the total's estimate —
# "NA" where it does not know
_PROGRESS = "sautium-progress %(progress.downloaded_bytes)s %(progress.total_bytes)s " \
            "%(progress.total_bytes_estimate)s"
_PROGRESS_RE = re.compile(r"^sautium-progress (\S+) (\S+) (\S+)")


def _progress_of(line: str):
    """The fraction a progress line says, or None for any other line."""
    m = _PROGRESS_RE.match(line.strip())
    if m is None:
        return None
    try:
        done = float(m.group(1))
    except ValueError:
        return None
    for total in (m.group(2), m.group(3)):
        try:
            if float(total) > 0:
                return done / float(total)
        except ValueError:
            continue
    return None


_WIPEOUT = object()


class YouTubeProvider(StreamProvider):
    # The demo channel: a track streams from here in full ONCE (see
    # streaming/demo.py) — this is an acquaintance tool, not a free
    # replacement for a streaming service.
    manifest = ProviderManifest(
        id="youtube", name="YouTube", kind="direct_url", lossless=False,
        demo_limited=True,
    )

    def __init__(self, ffmpeg_location: str | None = None, timeout: float = 120.0):
        # ffmpeg_location: directory containing ffmpeg, or None to use PATH.
        self._ffmpeg_location = ffmpeg_location
        self._timeout = timeout
        self._searches: dict = {}          # search string -> (ts, candidates)
        self._search_lock = threading.Lock()
        # Advisory only — yt-dlp decides at run time; this just surfaces a
        # degraded install at boot instead of one cryptic 403 per track.
        if not shutil.which("deno"):
            logger.warning("youtube: deno (yt-dlp's JS runtime) is not on PATH — "
                           "extraction runs on the deprecated runtime-less path "
                           "and breaks whenever YouTube moves")

    @staticmethod
    def _run(args: list, **kwargs) -> subprocess.CompletedProcess:
        """yt-dlp with `args`: the build in place, reading no configuration
        file and no plugin, in its minimal environment, its words in UTF-8
        both ways — a title in any script, whatever the system's code page.
        While no build is in place, or the one in place does not start, the
        provider is unavailable, and a refresh is asked for."""
        from . import service
        exe = ytdlp_release.executable()
        if exe is None:
            service.request_ytdlp_refresh()
            raise ProviderUnavailable("yt-dlp is not in place yet")
        if kwargs.get("text"):
            kwargs.update(encoding="utf-8", errors="replace")
        try:
            return subprocess.run([str(exe), "--ignore-config", "--no-plugin-dirs",
                                   "--encoding", "utf-8", *args],
                                  check=True, env=ytdlp_release.child_env(), **kwargs)
        except OSError as e:
            service.request_ytdlp_refresh()
            raise ProviderUnavailable(f"the yt-dlp build in place does not start: {e}") from e

    @staticmethod
    def _spawn(args: list) -> subprocess.Popen:
        """yt-dlp with `args` as _run starts it, as a child this fetch can
        kill — its cancel (fetching()) — and read as it goes: its lines in
        UTF-8 on both pipes."""
        from . import service
        exe = ytdlp_release.executable()
        if exe is None:
            service.request_ytdlp_refresh()
            raise ProviderUnavailable("yt-dlp is not in place yet")
        try:
            return subprocess.Popen([str(exe), "--ignore-config", "--no-plugin-dirs",
                                     "--encoding", "utf-8", *args],
                                    env=ytdlp_release.child_env(), stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
        except OSError as e:
            service.request_ytdlp_refresh()
            raise ProviderUnavailable(f"the yt-dlp build in place does not start: {e}") from e

    # Candidates to score before downloading one. Deep enough that an archive
    # channel holding a whole album surfaces on SEVERAL of its tracks — that
    # recurrence is the evidence _album_consensus is built on, and at 5 the
    # top hits of a track are crowded out by live takes and full-album rips.
    # 20 is one page of YouTube's answer: ten cost the same request.
    SEARCH_N = 20
    TITLE_CAP = 100  # YouTube's hard limit on a video title
    # Distinct tracks of one album a channel must carry before its uploads
    # count as that album's rip. One length-exact title match is a coincidence
    # a generic title ("Sleep") can produce; two on the same tracklist is a
    # rip. Raising it costs whole 2-track albums, lowering it buys guesses.
    ALBUM_CONSENSUS = 2

    def fetch(self, query: TrackQuery) -> FetchedAudio:
        return self._download(self._resolve(query).source_id)

    def _resolve(self, query: TrackQuery) -> ResolvedSource:
        """Pick the best video for ONE track, on the channel gate alone. A
        single track carries no album to corroborate an unattested upload
        against, so the consensus tier is out of reach here — resolve_batch is
        where a tracklist earns it."""
        return self._pick(query, self._flat_search(
            self._search(query)), {})

    def resolve_batch(self, queries: list, wanted: list) -> list:
        """Resolve the `wanted` indices of `queries`; the rest of the list is
        the albums those tracks sit on — evidence for the consensus tier, never
        work of its own. Returns a list parallel to `wanted`: ResolvedSource,
        None (no match) or a ProviderUnavailable (no answer — not a miss).

        What one row's search found answers its album's other rows too:
        YouTube returns an album's uploads to whichever of its tracks is asked.

        Lazy on purpose, in three rounds, each only for what the one before
        left without a source: the wanted rows' own searches; the other rows
        of their albums, so that a lone click still reaches the consensus
        tier; and once more with the album's name, for a title that names
        nothing on its own ("Peace", "Section I"). A row its own search
        answers costs one search, and an artist whose channel carries the
        album never pays more."""
        found: dict = {}                # index -> {video id: candidate} its own searches returned
        silent: dict = {}               # index -> the ProviderUnavailable its search raised
        results: dict = dict.fromkeys(wanted)

        def ask(idxs: list, album: bool = False) -> None:
            for i, cs in zip(idxs, self._search_all([self._search(queries[i], album) for i in idxs])):
                if isinstance(cs, ProviderUnavailable):
                    silent[i] = cs
                else:
                    found.setdefault(i, {}).update((c["id"], c) for c in cs)

        def settle() -> list:
            """Pick for every row still without a source; the rows left."""
            left, albums = [i for i, r in results.items() if r is None], {}
            for i in left:
                aid = queries[i].album_id
                if aid and aid not in albums:
                    rows = [j for j, q in enumerate(queries) if q.album_id == aid]
                    pool = {v: {**c, "neighbour": True} for j in rows for v, c in found.get(j, {}).items()}
                    name = self._borne_out([queries[j] for j in rows], list(pool.values()))
                    said = {j: replace(queries[j], album=name) for j in rows}
                    albums[aid] = pool, said, self._album_consensus(list(said.values()), list(pool.values()))
                pool, said, trusted = albums.get(aid) or ({}, {i: queries[i]}, {})
                results[i] = self._try_pick(said[i], list({**pool, **found.get(i, {})}.values()), trusted)
            return [i for i in left if results[i] is None and queries[i].album_id]

        ask(list(results))
        left = settle()
        albums = {queries[i].album_id for i in left}
        rest = [j for j, q in enumerate(queries) if q.album_id in albums and j not in results]
        if rest:
            ask(rest)
            left = settle()
        left = [i for i in left if _run(_words(queries[i].title), _key(queries[i].album)) is None]
        if left:
            ask(left, album=True)
            settle()
        return [silent.get(i) if results[i] is None else results[i] for i in wanted]

    @staticmethod
    def _search(query: TrackQuery, album: bool = False) -> str:
        return " ".join(p for p in (query.artist, query.album if album else "", query.title) if p)

    def _try_pick(self, query: TrackQuery, cands: list, trusted: dict):
        """_pick as a value: the source, None for no match, or the
        ProviderUnavailable its retry raised."""
        try:
            return self._pick(query, cands, trusted)
        except ProviderUnavailable as e:
            return e
        except ProviderError:
            return None

    def _search_all(self, searches: list) -> list:
        """The flat searches, concurrently. An entry is the candidate list,
        or the ProviderUnavailable that search raised."""
        from concurrent.futures import ThreadPoolExecutor

        def one(search):
            try:
                return self._flat_search(search)
            except ProviderUnavailable as e:
                return e
        if not searches:
            return []
        with ThreadPoolExecutor(max_workers=min(self.resolve_workers, len(searches)),
                                thread_name_prefix="yt-search") as ex:
            return list(ex.map(one, searches))

    def _borne_out(self, queries: list, cands: list) -> str:
        """The album's name with the words for another take that its own
        uploads bear out. A concert whose catalog title does not say so ("At
        Folsom Prison") says "live" on them; a studio album whose title has
        the word ("Live Through This") does not. Read off the album whole:
        which more of its rows are listed under on the artist's channels, the
        word or nothing — a studio album's concerts stand beside the album
        itself."""
        plain, rows, name = set(), {}, queries[0].album
        for n, q in enumerate(queries):
            key, gates, titled = _key(q.title), self._gates(q), _takes(_said(q.title, q.artist))
            for c in cands:
                if (key and c["duration"] and fits_length(q, c["duration"]) and _run(_words(c["title"]), key)
                        and any(g in _key(c["channel"]) for g in gates)):
                    said = _takes(_folded(c["title"])) - titled
                    for take in said:
                        rows.setdefault(take, set()).add(n)
                    if not said:
                        plain.add(n)
        for take in _takes(_folded(name)) & _EVENING:
            if len(plain) > len(rows.get(take, ())):
                name = re.sub(rf"\b{take}\b", " ", name, flags=re.I)
        return " ".join([name, *sorted(t for t, r in rows.items()
                                       if len(r) > len(plain) and len(r) >= len(queries) / 2)])

    def _album_consensus(self, queries: list, cands: list) -> dict:
        """The channels that carry one album (its rows, and every candidate
        its searches found): {channel key: the share of the rows it carries}.

        A band outside the distributor layer has no channel to gate on: no
        "- Topic" Art Tracks, no VEVO, no channel of its own, so every copy of
        its catalog sits on a listener's archive channel and the name gate
        wipes out the whole discography (Godspeed You! Black Emperor: ten
        albums unavailable while a length-exact rip sat at the top of every
        search). The evidence that replaces the name is STRUCTURAL: a channel
        that answers ALBUM_CONSENSUS different tracks of one tracklist, each
        under that track's own title and each at its catalog length, is
        holding a rip of that album — a coincidence no cover, no live take and
        no same-title stranger reproduces across a tracklist. It is corroboration,
        never a relaxation: a channel vouched for by nothing but its own search
        ranking is exactly what this refuses to trust.
        """
        votes: dict = {}
        for q in queries:
            for c in cands:
                if self._stands_for(q, c, own=False) and not self._of_another(q, c["channel"]):
                    votes.setdefault(norm_key(c["channel"]), set()).add(q.track_id or q.title)
        return {ch: len(tracks) / len(queries) for ch, tracks in votes.items()
                if len(tracks) >= self.ALBUM_CONSENSUS}

    def _of_another(self, query: TrackQuery, channel: str) -> bool:
        """Whether a channel is YouTube's own page ("<Artist> - Topic") of
        somebody else: his reading of the album, title for title (Erik Hall's
        Music for 18 Musicians), never a rip of it. A name in another script
        than ours says nothing: 大貫妙子 is "Taeko Ohnuki - Topic"."""
        name = _key(re.sub(r"\s*-\s*topic\s*$", "", _folded(channel)))
        if name == _key(channel) or name == "release":      # YouTube's page of no artist
            return False
        gates = [g for g in self._gates(query) if g.isascii()]
        return name.isascii() and bool(gates) and _key(query.artist).isascii() and not any(
            g in name or SequenceMatcher(None, name, g).ratio() >= _SAME_SPELLING for g in gates)

    @staticmethod
    def _gates(query: TrackQuery) -> list:
        """The names a source must carry to be this query's artist: the credit,
        its MB alternates, and — where the catalog names them — the performers.
        A release can be filed under either (a work is issued under its composer
        as readily as under the ensemble playing it), so both are admitted."""
        names = (query.artist, *query.artist_alts, *query.performers)
        return [g for g in (_key(a) for a in names) if g]

    def _is_artists(self, query: TrackQuery, c: dict) -> bool:
        """Whether the channel is the artist's own — his name and nothing
        else — where the gate admits any that carries it."""
        name = re.sub(r"(topic|vevo|official|channel|music|tv)+$", "", _key(c["channel"]))
        return name in self._gates(query)

    def _stands_for(self, query: TrackQuery, c: dict, own: bool, unexplained: bool = False) -> bool:
        """Whether a candidate is the query's recording as far as its listing
        says: its title names the work and no other take of it, at a length
        the catalog attests. `own` = the channel names the artist, so a title
        need not (an official upload names the track alone); `unexplained` =
        a bracket of its title may claim what nothing explains."""
        if not (own or c["duration"]) or not fits_length(query, c["duration"]) \
                or _another_take(query, c["title"]):
            return False
        gates, ours = self._gates(query), _words(query.title)
        off = length_offset(query, c["duration"])
        if not unexplained and _unexplained(query, c["title"]):
            return False
        listed = _listed_words(query, c["title"])
        # The artist's name is taken off first: a track named as the band is
        # ("Buena Vista Social Club") is in every title of theirs
        theirs, work = (_unnamed(w, gates) for w in (_words(c["title"]), listed))
        key, text = "".join(ours), _key(c["title"])
        if not key:                         # "…": nothing to read, so the same signs
            return own and _folded(query.title).strip() in _folded(c["title"])
        if ours in (listed, work):
            return True                     # an upload that names the work alone
        named = own or any(g in text for g in gates)
        if not named:
            return False
        # A title that outruns YouTube's cap is ours cut off there
        if len(c["title"]) >= self.TITLE_CAP and key.startswith(text):
            return True
        at = _run(theirs, key)
        if at is not None:
            # A title that says more than ours ("Sour Sour Times", "Free Ride")
            # may be another piece: the length must then be close
            said = _unnamed(_listed_words(query, _BRACKETS_RE.sub(" ", _folded(c["title"]))), gates)
            if _run(said, key) and off is not None and off > 0.3:
                more = set(_unnamed(said, [key])) - set(_words(query.album)) - {"and", "the", "by", "from"}
                if any(w.isalpha() for w in more):
                    return False
            # "August Twelve ii": a number after our title makes it another
            # piece — unless the length is ours to the second ("Pulses II" is
            # what a label calls the second "Pulses" of one album)
            follows = theirs[at[1]] if at[1] < len(theirs) else ""
            return not (follows.isdigit() and len(follows) < 3) or (off is not None and off <= 0.1)
        if _UNSPACED_RE.search(query.title) and key in text:
            return True
        letters, mine = ("".join(ch for w in ws for ch in w if ch.isalpha()) for ws in (work, ours))
        if not letters or letters.isascii() != mine.isascii():
            # A title with no word in it ("#3": Aphex Twin's own uploads of an
            # album that names no track), or one in another script than ours,
            # says nothing against ours. The length alone speaks, so it must
            # be close, and the video one that this row's own search returned.
            return (own and bool(work) and not c.get("neighbour")
                    and off is not None and off <= (0.3 if letters else 0.5))
        head = _words(_BRACKETS_RE.sub(" ", query.title))
        if work == head and not _OTHER_TAKE_RE.search(_folded(query.title)):
            return True                     # "Karina" for "Karina (Domingo no Grajaú)"
        return (_numbers(work) == _numbers(ours)
                and SequenceMatcher(None, "".join(work), key).ratio() >= _SAME_SPELLING)

    def _pick(self, query: TrackQuery, cands: list, trusted: dict) -> ResolvedSource:
        """Choose the source among one track's candidates. `trusted` = channels
        this track's album has vouched for (empty for a lone track)."""
        search = self._search(query)

        # Artist gate on the CHANNEL: YouTube full-text search returns wrong-artist
        # covers and same-title different songs for obscure artists; with duration-
        # dominant scoring one of those would win and stream the WRONG recording
        # (often not even downloadable — "video not available"). The reliable artist
        # signal is the channel — official "<Artist> - Topic" Art Tracks, VEVO, or
        # the artist's own channel — NOT the title (covers name the original artist
        # in their title, e.g. a "Duo Diamanti" upload titled "Musica Nuda - Lunedì").
        # Any MB-canonical alternate satisfies the gate — YouTube channels a band
        # under its canonical name even when our credit is a lineup variant. A
        # gate wipe-out retries the search ONCE under the canonical name. Where
        # the credit names PERFORMERS they are the gate instead (see _gates):
        # "Steve Reich and Musicians - Topic" carries the composer's name and so
        # passed for an album played by Ensemble Contrechamps — another reading
        # of the same work, two of whose sections happened to fit the length.
        gates = self._gates(query)

        def named(pool: list) -> list:
            return [c for c in pool if any(g in _key(c["channel"]) for g in gates)] if gates else pool

        def of_the_two(pool: list) -> list:
            # The channel's name says whose uploads these are, never which: an
            # artist's own channel holds his concerts and every other album at
            # the same few lengths. The listing itself must stand for the track.
            fit = [c for c in named(pool) if self._stands_for(query, c, own=True)]
            if fit or query.performers:
                return fit
            # No channel of the artist's carries the recording, but this
            # track's ALBUM may have vouched for one (_album_consensus): a
            # channel holding the tracklist under its own titles at its own
            # lengths. Its upload for this track is admissible — under the same
            # test. Corroborated, never merely plausible: with `trusted` empty
            # (a lone track, or an album that vouched for nobody) this tier
            # does not exist and the resolve fails instead of guessing.
            #
            # It is also refused outright for a performed work. The tier reads
            # a channel answering several of one tracklist as holding a rip of
            # it — true for a band whose titles are its own, false for a work
            # every ensemble records under the SAME section names at nearly the
            # same lengths: Colin Currie's Music for 18 Musicians matched four
            # sections of Ensemble Contrechamps' reading (291 s against 289,
            # 81 against 85) and that was enough to vouch for the whole
            # channel. Where MB names the performers, only a channel that names
            # them will do.
            return [c for c in pool if norm_key(c["channel"]) in trusted
                    and self._stands_for(query, c, own=False)]

        def standing(pool: list) -> list:
            if not _takes(_folded(query.album)) & _EVENING:
                return of_the_two(pool)
            # An album that is an evening: a listing that says so before one
            # that does not, which is the studio's unless the length is ours
            return (of_the_two([c for c in pool if _takes(_folded(c["title"])) & _EVENING])
                    or [c for c in of_the_two(pool) if (length_offset(query, c["duration"]) or 0.0) <= 0.3])

        fit = standing(cands)
        if not fit and query.artist_alts and not query.performers:
            alt = self._flat_search(f"{query.artist_alts[0]} {query.title}".strip())
            seen = {c["id"] for c in cands}
            cands = cands + [c for c in alt if c["id"] not in seen]
            fit = standing(cands)
        if not cands:
            logger.debug("youtube: no results for %r", search)
            raise Refused("not_found", "youtube: no results")
        if not fit:
            # Last, the artist's own upload whose bracket nothing explains
            # ("Breathe (In the Air)" for MusicBrainz's "Breathe"), to the
            # second. After the album's channel: Radiohead's own "House of
            # Cards (Scotch Mist)" is a webcast, two seconds off the album's.
            fit = [c for c in cands if self._is_artists(query, c)
                   and (off := length_offset(query, c["duration"])) is not None and off <= 0.3
                   and self._stands_for(query, c, own=True, unexplained=True)]
        if not fit:
            matched = named(cands)
            logger.debug("youtube: no match for %r: %d of %d listings on a channel of the artist's",
                         search, len(matched), len(cands))
            raise Refused("no_match", self._why_not(query, matched))
        best = max(fit, key=lambda c: self._score(c, query, trusted))
        logger.debug("youtube resolve %r -> %s (%ss, %s)",
                     search, best["id"], best["duration"], best["channel"])
        return ResolvedSource(
            source_id=best["id"], duration=best["duration"],
            artwork_url=f"https://i.ytimg.com/vi/{best['id']}/hqdefault.jpg")

    @staticmethod
    def _why_not(query: TrackQuery, matched: list) -> str:
        """The refusal in words, for the log and the fetch's error."""
        if not matched:
            return "youtube: no artist match"
        lens, timed = attested_lengths(query), [c for c in matched if c["duration"]]
        if any(fits_length(query, c["duration"]) for c in matched) or not (lens and timed):
            return "youtube: no listing of this recording"
        nearest = min(timed, key=lambda c: min(abs(c["duration"] - w) for w in lens))
        return (f"youtube: no length match (catalog {'/'.join(f'{w:.0f}s' for w in lens)}, "
                f"nearest {nearest['duration']:.0f}s)")

    _SEARCH_TTL_S = 3600.0

    def _flat_search(self, search: str) -> list[dict]:
        # Remembered for the chain's lifetime: the consensus tier re-reads an
        # album's searches on every row of it a listener clicks, and each
        # search is a yt-dlp process.
        now = time.monotonic()
        with self._search_lock:
            hit = self._searches.get(search)
        if hit and now - hit[0] < self._SEARCH_TTL_S:
            return hit[1]
        args = [f"ytsearch{self.SEARCH_N}:{search}", "--flat-playlist",
                "--no-warnings", "--quiet",
                "--print", "%(id)s\t%(title)s\t%(duration)s\t%(channel)s"]
        try:
            out = self._run(args, timeout=self._timeout, capture_output=True, text=True).stdout
        except subprocess.TimeoutExpired as e:
            raise ProviderUnavailable("youtube search timeout") from e
        except subprocess.CalledProcessError as e:
            # An empty search exits 0 with no lines; a non-zero exit is the
            # search itself failing, which says nothing about the track.
            raise ProviderUnavailable(f"youtube search failed (exit {e.returncode})") from e

        cands = []
        for line in out.splitlines():
            p = line.split("\t")
            if len(p) < 4 or not p[0]:
                continue
            try:
                dur = float(p[2]) if p[2] not in ("NA", "", "None") else None
            except ValueError:
                dur = None
            cands.append({"id": p[0], "title": p[1], "duration": dur, "channel": p[3]})
        with self._search_lock:
            for k, (ts, _c) in list(self._searches.items()):
                if now - ts >= self._SEARCH_TTL_S:
                    self._searches.pop(k, None)
            self._searches[search] = (now, cands)
        return cands

    def _score(self, c: dict, query: TrackQuery, trusted: dict) -> float:
        # Every candidate here stands for the track (_stands_for): length
        # orders them, the closest verified listing first, one with no length
        # last. Among near-equal ones whose upload it is decides: the artist's
        # own channel, not one that merely carries the name ("ArchiveOfTheCure"),
        # and the channel that holds most of the album, so an album comes from
        # one transfer. A censored edit is taken only where nothing else is.
        s = 0.0
        off = length_offset(query, c["duration"])
        if off is not None:
            s += 100 - off * 40
        if self._is_artists(query, c):
            s += 10
        s += 20 * trusted.get(norm_key(c["channel"]), 0.0)
        if not any(ch.isalpha() for ch in c["title"]):
            s -= 50                                 # "#13" only where "Blue Calx" is not found
        if re.search(r"\bclean\b", _folded(c["title"])) and "clean" not in _words(query.title):
            s -= 15
        return s

    def _download_run(self, args: list, video_id: str):
        """Run the download: its progress lines reported to the fetch's
        context, the child killed on its cancel (FetchCancelled) or past the
        timeout. Returns None when it exited cleanly, else what it wrote on
        stderr."""
        ctx = fetching()
        proc = self._spawn(args)
        errors: list = []

        def read_out() -> None:
            for line in proc.stdout:
                fraction = _progress_of(line)
                if fraction is not None:
                    ctx.progress(fraction)

        def read_err() -> None:
            for line in proc.stderr:
                if _progress_of(line) is None:
                    errors.append(line)
        readers = [threading.Thread(target=fn, daemon=True, name="yt-dlp-pipe")
                   for fn in (read_out, read_err)]
        for t in readers:
            t.start()
        unhook = ctx.on_cancel(proc.kill)
        try:
            try:
                code = proc.wait(timeout=self._timeout)
            except subprocess.TimeoutExpired as e:
                proc.kill()
                proc.wait()
                raise ProviderError(f"youtube download timeout: {video_id}") from e
        finally:
            unhook()
            for t in readers:
                t.join()
        if ctx.cancelled.is_set():
            raise FetchCancelled(f"youtube download of {video_id} cancelled")
        return None if code == 0 else "".join(errors)

    def _download(self, video_id: str) -> FetchedAudio:
        # Download bestaudio -> ffmpeg -> FLAC (HQPlayer can't decode AAC). Temp
        # dir is a transient buffer, deleted at once — no persisted rip.
        url = f"https://www.youtube.com/watch?v={video_id}"
        with tempfile.TemporaryDirectory(prefix="sautium-yt-") as tmp:
            # Warnings stay on: they are read only on failure, and yt-dlp's
            # "no JS runtime" one names the actual cause of a 403.
            # formats=dashy re-expresses the same audio stream as range
            # fragments, which download concurrently — YouTube shapes a single
            # connection well below the link (measured 2.9 s -> 2.6 s for a
            # 4.5-min track, byte-identical output). Fragments of ONE track a
            # listener is waiting on; the cross-track fetch stays sequential,
            # which is the part that must not look like a bulk pull.
            args = [url, "-x", "--audio-format", "flac",
                    "--no-playlist", "--quiet", "--progress", "--newline",
                    "--progress-template", f"download:{_PROGRESS}",
                    "--extractor-args", "youtube:formats=dashy",
                    "--concurrent-fragments", "8",
                    "-o", os.path.join(tmp, "t.%(ext)s")]
            if self._ffmpeg_location:
                args += ["--ffmpeg-location", self._ffmpeg_location]
            err = self._download_run(args, video_id)
            if err is not None:
                lines = [ln for ln in err.splitlines() if ln.strip()]
                detail = lines[-1][-300:] if lines else ""
                if "No supported JavaScript runtime" in err:
                    detail += " (yt-dlp found no JS runtime — install deno)"
                if _STALE_BUILD_RE.search(err):
                    # How YouTube tells us our yt-dlp no longer speaks its
                    # protocol (2026-08-18: every download 403'd on a stable
                    # build). Asking costs this track nothing — it already
                    # failed — and the refresh is rate-limited upstream.
                    from . import service
                    service.request_ytdlp_refresh()
                raise ProviderError(f"youtube download failed for {video_id}: {detail}")
            flacs = glob.glob(os.path.join(tmp, "*.flac"))
            if not flacs:
                raise ProviderError(f"youtube: no audio for {video_id}")
            with open(flacs[0], "rb") as f:
                data = f.read()
        logger.info("youtube fetch ok: %s (%d KiB FLAC)", video_id, len(data) // 1024)
        # FLAC container, but a lossy source — lossless=False for provenance.
        return FetchedAudio(data=data, mime="audio/flac", lossless=False)
