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
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter
from dataclasses import replace
from typing import NamedTuple, Optional

import api_cooldown

from . import video_title as vt
from . import ytdlp_release
from .base import (CONVERT_S, FetchCancelled, FetchedAudio, ProviderError, ProviderManifest,
                   ProviderUnavailable, Refused, ResolvedSource, StreamProvider, TrackQuery,
                   attested_lengths, fetching, fits_length, length_offset, norm_key)

logger = logging.getLogger(__name__)


# A download that dies on the signed URL — the failure shape of a yt-dlp that
# has fallen behind YouTube. Deliberately narrow: "video unavailable", geo
# blocks and no-match errors say something about the TRACK, not about us.
_STALE_BUILD_RE = re.compile(r"HTTP Error 403|nsig|signature", re.I)
# A search YouTube refuses to answer, as yt-dlp tells it: this address has asked
# too much. Any other failure (a cut connection, a timeout) says nothing of the
# next one.
_REFUSED_RE = re.compile(r"HTTP Error (?:403|429)|not a bot|captcha|unusual traffic", re.I)


# The line yt-dlp writes for each step of a download (--progress-template),
# read for the fetch's progress: downloaded, total, the total's estimate —
# "NA" where it does not know
_PROGRESS = "sautium-progress %(progress.downloaded_bytes)s %(progress.total_bytes)s " \
            "%(progress.total_bytes_estimate)s"
_PROGRESS_RE = re.compile(r"^\s*sautium-progress (\S+) (\S+) (\S+)")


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


# The revision of what this matcher takes (ProviderManifest.matcher_rev): this
# module's and video_title's rules of which listing is the recording, and what
# they read of .base (the lengths' tolerance, fits_length, norm_key). RAISED
# with every change of what they accept or refuse — an analysis keeps the video
# it was made from beside the revision that chose it, and only a raised number
# tells the videos an earlier rule took from this one's. 1: SEED-COVER-2
# (2026-12-22); what was analysed before it names no video and no revision.
MATCHER_REV = 1

# One page of YouTube's answer: ten listings cost the same request. Deep enough
# that a channel holding a whole album surfaces on several of its tracks.
SEARCH_N = 20
# How many of an album's titles a channel must hold before its uploads count as
# that album's. One length-exact title is a coincidence a generic one ("Sleep")
# can produce; two on one tracklist is a rip.
ALBUM_CONSENSUS = 2
# How near a listing must be that says less than our whole title: this share of
# the tolerance (base.recording_tolerance), 2 s of a song's seven
NEAR = 0.3
# ... and one that could be another performance: on a concert, a listing that
# does not say it is one; a performed work's on the page of its composer
SAME_PERFORMANCE_S = 3.0
# How far apart two tellings of one length are: a catalog's rounding
A_SECOND_OR_TWO = 2.0


class _Listing(NamedTuple):
    """A listing as one row of the album hears it."""
    video: str
    seconds: Optional[float]
    title: str
    channel: str
    said: vt.Reading
    own: int                # whose channel (vt.Context.owner)
    off: float              # its length from the row's, as a share of the tolerance; inf where nothing measures it
    near: bool              # ... within SAME_PERFORMANCE_S


class _Album:
    """The rows of one album and every listing their searches found, read
    together: what no listing says by itself — whether the album is a concert,
    whose channel holds it — the tracklist does.

    The evidence, in its order:

    1. the title names the track and nothing else (video_title);
    2. it says no take that neither the track nor the album as a whole is
       (`takes`);
    3. its length is the track's, the closer the less the title says;
    4. the channel is the artist's, or one the album vouches for
       (`channels`);
    5. one video is one row's: the row's it fits best (`settle`)."""

    def __init__(self, queries: dict):
        """`queries` = {row: TrackQuery}, in the tracklist's order."""
        keys, contexts, seen = {i: vt.title_key(q.title) for i, q in queries.items()}, {}, Counter()
        count, titles = Counter(keys.values()), frozenset(keys.values())
        self.tracks = {}
        for i, q in queries.items():
            whose = (q.artist, q.artist_alts, q.performers, q.album_artists, q.album)
            if whose not in contexts:
                contexts[whose] = vt.Context(q)
            seen[keys[i]] += 1
            self.tracks[i] = vt.Track(q, contexts[whose], titles, seen[keys[i]] if count[keys[i]] > 1 else 0)
        self.twins = {i: [j for j in queries if j != i and keys[j] == keys[i]] for i in queries}
        self.found: dict = {}                               # row -> the ids its own searches found
        self.heard: dict = {}                               # video id -> candidate, whichever row's search it was
        self.stands: dict = {i: [] for i in queries}        # row -> the listings that may be it

    def hear(self, row: int, cands: list) -> None:
        """What a search made for `row` found answers the album's other rows
        too: YouTube returns an album's uploads to whichever of its tracks is
        asked."""
        self.found.setdefault(row, set()).update(c["id"] for c in cands)
        for c in cands:
            if c["id"] not in self.heard:
                self.heard[c["id"]] = c
                for i, track in self.tracks.items():
                    if fits_length(track.query, c["duration"]) and (said := track.against(c["title"], c["channel"])).how:
                        self.stands[i].append(self._listing(track, c, said))

    @staticmethod
    def _listing(track: vt.Track, c: dict, said: vt.Reading) -> _Listing:
        off = length_offset(track.query, c["duration"])
        near = off is not None and any(abs(c["duration"] - w) <= SAME_PERFORMANCE_S for w in attested_lengths(track.query))
        return _Listing(c["id"], c["duration"], c["title"], c["channel"], said, track.context.owner(c["channel"]),
                        math.inf if off is None else off, near)

    def takes(self) -> frozenset:
        """The takes the album as a whole is. Remixes or instrumentals by its
        title alone: the originals stand beside them at the same lengths. A
        concert by its uploads: "At Folsom Prison" is listed "(Live at …)" on
        the artist's own channel, "Live Through This" is a studio album. Each
        row counts for the listing nearest its length — a studio album's
        concerts stand beside the album itself, seldom nearer."""
        plain = live = 0
        for i in self.tracks:
            offs = {True: 1.0, False: 1.0}
            for x in self.stands[i]:
                if x.own and x.said.how >= vt.RETOLD and x.said.takes <= vt.EVENING:
                    offs[bool(x.said.takes)] = min(x.off, offs[bool(x.said.takes)])
            studio = offs[False] if offs[False] <= NEAR else 1.0
            plain += studio < 1.0 and studio <= offs[True]
            live += offs[True] < 1.0 and offs[True] <= studio
        titled = next(iter(self.tracks.values())).context.album_takes
        if titled & vt.EVENING:
            concert = live >= plain
        else:
            concert = live > plain and live >= max(ALBUM_CONSENSUS, len(self.tracks) / 2)
        # An evening is told in any of its words: "Unplugged" is "live"
        return titled & vt.MADE_OVER | (vt.EVENING if concert else frozenset())

    def _line(self, i: int, x: _Listing, takes: frozenset) -> Optional[int]:
        """A listing's place in line for a row by the take it says and its
        length, or None where it is not the row's. On a concert's album a
        listing comes second that names another evening and third that names
        none, and both only to the second."""
        said, track = x.said, self.tracks[i]
        if not said.takes - said.named <= takes:
            return None
        if x.off > NEAR and said.how < vt.RETOLD:
            return None
        if said.how == vt.SILENT and x.video not in self.found.get(i, ()):
            return None
        # The whole album is listed under its name, and only a length tells it
        # from its title track
        if x.off == math.inf and (track.key == track.context.album or "album" in vt.words(x.title)):
            return None
        says = said.takes | track.takes.keys()
        if takes & vt.MADE_OVER and not takes & vt.MADE_OVER & says:
            return None                         # the original beside the album of its remixes
        line = 0
        if takes & vt.EVENING:
            line = 1 if said.elsewhere else 0 if says & vt.EVENING else 2
        # A performed work's titles are every ensemble's: on its composer's
        # page, to the second too
        if line or track.context.players and not track.context.owner(x.channel, track.context.players):
            return line if x.near else None
        return line

    def channels(self, takes: frozenset) -> tuple:
        """(the channels the album vouches for; {channel: the share of the
        album's rows it holds close to their lengths}).

        A band outside the distributor layer has no channel to gate on: no
        "- Topic" Art Tracks, no VEVO, no channel of its own, so every copy of
        its catalog sits on a listener's archive or on its label's page
        (Godspeed You! Black Emperor: ten albums). The evidence that replaces
        the name is STRUCTURAL: a channel that holds two of one tracklist's
        titles, in two videos, as long as the catalog's, holds that album. It
        is refused for a performed work, whose titles and lengths are every
        ensemble's (Colin Currie's Music for 18 Musicians against Ensemble
        Contrechamps')."""
        titles, videos, rows = {}, {}, {}
        for i, track in self.tracks.items():
            for x in self.stands[i]:
                if self._line(i, x, takes) is None:
                    continue
                if x.off <= NEAR:
                    rows.setdefault(x.channel, set()).add(i)
                if (x.said.how >= vt.RETOLD and x.off <= 1 and not track.context.players
                        and not track.context.of_another(x.title, x.channel) and not track.context.plays_over(x.channel)):
                    titles.setdefault(x.channel, set()).add(track.key)
                    videos.setdefault(x.channel, set()).add(x.video)
        return ({ch for ch in titles if min(len(titles[ch]), len(videos[ch])) >= ALBUM_CONSENSUS},
                {ch: len(held) / len(self.tracks) for ch, held in rows.items()})

    def settle(self) -> dict:
        """{row: its _Listing} for every row that has one."""
        takes = self.takes()
        vouched, share = self.channels(takes)
        claims = []
        for i, track in self.tracks.items():
            for x in self.stands[i]:
                line = self._line(i, x, takes)
                if line is not None and (x.own or x.channel in vouched and x.seconds):
                    place = (line, x.said.how == vt.SILENT, not x.own, x.said.how == vt.NEARLY)
                    claims.append((place, -self._score(track, x, share.get(x.channel, 0.0)), i, x))
        claims.sort(key=lambda claim: claim[:3])
        # A title that says nothing is borne out by the album or not at all:
        # its channel holds most of it, each row in a video of its own
        for channel in {x.channel for _place, _score, _i, x in claims if x.said.how == vt.SILENT}:
            held = self._give([claim for claim in claims if claim[3].channel == channel and claim[3].said.how == vt.SILENT])
            if len(held) <= max(ALBUM_CONSENSUS, len(self.tracks) / 2):
                claims = [claim for claim in claims if claim[3].channel != channel or claim[3].said.how > vt.SILENT]
        return self._give(claims)

    def _give(self, claims: list) -> dict:
        """One video to one row, the best claim first."""
        given: dict = {}
        taken: set = set()
        for _place, _score, i, x in claims:
            if i not in given and x.video not in taken and self._whose(i, x, given):
                given[i] = x
                taken.add(x.video)
        return given

    def _whose(self, i: int, x: _Listing, given: dict) -> bool:
        """Between rows of one title (Fratres, twice on Tabula Rasa) a listing is
        the one's that has a guest as it has, and whose length it is nearer.
        Where neither tells, two uploads of one channel are two tracks, and two
        channels' may be one."""
        def far(j: int) -> float:
            lengths = attested_lengths(self.tracks[j].query) if x.seconds else ()
            return min((abs(x.seconds - w) for w in lengths), default=0.0)

        def guest(j: int) -> bool:
            return vt.credits(self.tracks[j].query.title)
        for j in self.twins[i]:
            if guest(i) != guest(j):
                if guest(i) != vt.credits(x.title):
                    return False
            elif far(j) + A_SECOND_OR_TWO < far(i):
                return False
            elif far(j) <= far(i) + A_SECOND_OR_TWO and j in given and given[j].channel != x.channel:
                return False
        return True

    @staticmethod
    def _score(track: vt.Track, x: _Listing, share: float) -> float:
        """The length first; among near-equal ones the plainer title, the
        artist's own page before a channel that only carries the name, and the
        channel that holds most of the album, so that it comes from one
        transfer. A censored edit is taken where nothing else is."""
        clean = "clean" in vt.words(x.title) and "clean" not in vt.words(track.query.title)
        return -40 * x.off + 10 * (x.said.how == vt.SAID) + 10 * (x.own == vt.PAGE) + 20 * share - 15 * clean

    def in_doubt(self, i: int, x: _Listing) -> bool:
        """Whether the album's other rows may yet better a pick: it says less
        than our whole title or is only roughly as long, or the album may be a
        concert and the pick not, or the other way round."""
        live = bool(x.said.takes)
        return (x.said.how < vt.RETOLD or x.off > NEAR or not live and bool(self.tracks[i].context.album_takes)
                or any(y.own and y.said.how >= vt.RETOLD and y.said.takes <= vt.EVENING and bool(y.said.takes) != live
                       and y.off <= x.off + 0.15 for y in self.stands[i]))


class YouTubeProvider(StreamProvider):
    # The demo channel: a track streams from here in full ONCE (see
    # streaming/demo.py) — this is an acquaintance tool, not a free
    # replacement for a streaming service.
    manifest = ProviderManifest(
        id="youtube", name="YouTube", kind="direct_url", lossless=False,
        demo_limited=True, matcher_rev=MATCHER_REV,
    )
    # One pace for the process: the searches under way at once, whoever asks
    _search_slots = threading.BoundedSemaphore(StreamProvider.resolve_workers)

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

    def fetch(self, query: TrackQuery) -> FetchedAudio:
        video = self._resolve(query).source_id
        return replace(self._download(video), source_id=video)

    def _resolve(self, query: TrackQuery) -> ResolvedSource:
        """The best video for ONE track. It carries no album to corroborate an
        unattested upload against: resolve_batch is where a tracklist does."""
        album = _Album({0: query})
        got = self._resolve_albums({0: query}, [0], {0: album})[0]
        if isinstance(got, ProviderUnavailable):
            raise got
        if got is None:
            raise self._refusal(query, album)
        return got

    def resolve_batch(self, queries: list, wanted: list) -> list:
        """Resolve the `wanted` indices of `queries`; the rest of the list is
        the albums those tracks sit on — evidence (_Album), never work of its
        own. Returns a list parallel to `wanted`: ResolvedSource, None (no
        match) or a ProviderUnavailable (no answer — not a miss)."""
        rows: dict = {}                 # album -> its rows; a row with no album is an album of its own
        for i, q in enumerate(queries):
            rows.setdefault(q.album_id or i, {})[i] = q
        needed = {queries[i].album_id or i for i in wanted}
        albums = {i: album for on in needed for album in (_Album(rows[on]),) for i in rows[on]}
        return self._resolve_albums(dict(enumerate(queries)), list(wanted), albums)

    def _resolve_albums(self, queries: dict, wanted: list, albums: dict) -> list:
        """What one row's search found answers its album's other rows too:
        YouTube returns an album's uploads to whichever of its tracks is asked.

        Lazy on purpose, in rounds, each only for what the one before left
        without a source, or with one in doubt: the wanted rows' own searches;
        the artist's first alternate name; the other rows of their albums, so
        that a lone click still reaches the album's evidence; and once more
        with the album's name, for a title that names nothing on its own
        ("Peace", "Section I"). A row whose own search got no answer asks for
        nothing more."""
        silent: dict = {}               # index -> the ProviderUnavailable its search raised
        picks: dict = {}

        def ask(searches: dict) -> list:
            """Search, and the wanted rows still to be answered."""
            for i, cs in zip(searches, self._search_all(list(searches.values()))):
                if isinstance(cs, ProviderUnavailable):
                    silent[i] = cs
                else:
                    albums[i].hear(i, cs)
            for album in {id(albums[i]): albums[i] for i in wanted}.values():
                given = album.settle()
                picks.update((i, given.get(i)) for i in album.tracks)
            return [i for i in wanted if i not in silent and (
                picks[i] is None or not all(j in albums[i].found or j in silent for j in albums[i].tracks)
                and albums[i].in_doubt(i, picks[i]))]

        left = ask({i: self._search(queries[i]) for i in wanted})
        alternates = {i: search for i in left if picks[i] is None and (search := self._alternate(queries[i]))}
        if alternates:
            left = ask(alternates)
        rest = {j: self._search(queries[j]) for i in left for j in albums[i].tracks
                if j not in albums[i].found and j not in silent}
        if rest:
            left = ask(rest)
        again = {i: self._search(queries[i], album=True) for i in left if picks[i] is None and queries[i].album_id
                 and not any(vt.runs(vt.words(queries[i].title), vt.key(queries[i].album)))}
        if again:
            ask(again)
        # A row left without a source while a search of its album had no answer
        # is not known to be nowhere
        return [self._source(picks[i]) if picks[i] is not None else
                next((silent[j] for j in (i, *albums[i].tracks) if j in silent), None) for i in wanted]

    @staticmethod
    def _source(x: _Listing) -> ResolvedSource:
        logger.debug("youtube resolve -> %s (%ss, %s)", x.video, x.seconds, x.channel)
        return ResolvedSource(source_id=x.video, duration=x.seconds,
                              artwork_url=f"https://i.ytimg.com/vi/{x.video}/hqdefault.jpg")

    @staticmethod
    def _refusal(query: TrackQuery, album: _Album) -> Refused:
        """Why a track has no source, for the log and the fetch's error."""
        if not album.heard:
            return Refused("not_found", "youtube: no results")
        lens = attested_lengths(query)
        matched = [c for c in album.heard.values() if album.tracks[0].context.owner(c["channel"])]
        if not matched:
            return Refused("no_match", "youtube: no artist match")
        timed = [c for c in matched if c["duration"]]
        if any(fits_length(query, c["duration"]) for c in matched) or not (lens and timed):
            return Refused("no_match", "youtube: no listing of this recording")
        nearest = min(timed, key=lambda c: min(abs(c["duration"] - w) for w in lens))
        return Refused("no_match", f"youtube: no length match (catalog {'/'.join(f'{w:.0f}s' for w in lens)}, "
                                   f"nearest {nearest['duration']:.0f}s)")

    @staticmethod
    def _search(query: TrackQuery, album: bool = False) -> str:
        return " ".join(p for p in (query.artist, query.album if album else "", query.title) if p)

    @staticmethod
    def _alternate(query: TrackQuery) -> str:
        """The search under the artist's canonical name — YouTube channels a
        band under it even when our credit is a lineup variant. None for a
        performed work: its performers are the gate, whatever else the
        composer is called."""
        if not query.artist_alts or query.performers:
            return ""
        return f"{query.artist_alts[0]} {query.title}".strip()

    def _search_all(self, searches: list) -> list:
        """The flat searches, concurrently, one that several rows share made
        once. An entry is the candidate list, or the ProviderUnavailable that
        search raised."""
        from concurrent.futures import ThreadPoolExecutor

        def one(search):
            try:
                return self._flat_search(search)
            except ProviderUnavailable as e:
                return e
        if not searches:
            return []
        once = list(dict.fromkeys(searches))
        with ThreadPoolExecutor(max_workers=min(self.resolve_workers, len(once)),
                                thread_name_prefix="yt-search") as ex:
            answers = dict(zip(once, ex.map(one, once)))
        return [answers[search] for search in searches]

    _SEARCH_TTL_S = 3600.0

    def _flat_search(self, search: str) -> list[dict]:
        # Remembered for the chain's lifetime: the album's evidence re-reads
        # its searches on every row of it a listener clicks, and each search
        # is a yt-dlp process.
        now = time.monotonic()
        with self._search_lock:
            hit = self._searches.get(search)
        if hit and now - hit[0] < self._SEARCH_TTL_S:
            return hit[1]
        with self._search_slots:
            out = self._ask(search)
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

    def _ask(self, search: str) -> str:
        """One search's answer, or ProviderUnavailable. A refusal pauses every
        search of this process (api_cooldown), so an album's others, waiting
        for their slot, are never made."""
        source = self.manifest.id
        if api_cooldown.cooling_down(source):
            raise ProviderUnavailable("youtube refused a search")
        try:
            out = self._run([f"ytsearch{SEARCH_N}:{search}", "--flat-playlist", "--no-warnings", "--quiet",
                             "--print", "%(id)s\t%(title)s\t%(duration)s\t%(channel)s"],
                            timeout=self._timeout, capture_output=True, text=True).stdout
        except subprocess.TimeoutExpired as e:
            raise ProviderUnavailable("youtube search timeout") from e
        except subprocess.CalledProcessError as e:
            # An empty search exits 0 with no lines; a non-zero exit is the
            # search itself failing, which says nothing about the track.
            refused = _REFUSED_RE.search(e.stderr or "")
            if not refused:
                raise ProviderUnavailable(f"youtube search failed (exit {e.returncode})") from e
            with self._search_lock:             # several under way are refused together: one strike
                if not api_cooldown.cooling_down(source):
                    api_cooldown.arm(source, f"youtube refused a search: {refused.group(0)}")
            raise ProviderUnavailable("youtube refused a search") from e
        with self._search_lock:                 # an answer begun before a refusal is no word against it
            if not api_cooldown.cooling_down(source):
                api_cooldown.clear(source)
        return out

    def _download_run(self, args: list):
        """Run the download: its progress lines reported to the fetch's
        context, the child killed on its cancel (FetchCancelled) or once it
        has said nothing for the timeout — bytes that still come are never
        cut off, however slow the link or long the track. Returns None when
        it exited cleanly, else what it wrote on stderr."""
        ctx = fetching()
        proc = self._spawn(args)
        errors: list = []
        silent_past = time.monotonic() + self._timeout

        def heard(line: str) -> bool:
            nonlocal silent_past
            if _PROGRESS_RE.match(line) is None:
                return False
            fraction = _progress_of(line)
            ctx.progress(fraction)
            # the last byte is here: what is left is the conversion, which
            # speaks to nobody and says nothing
            silent_past = time.monotonic() + (CONVERT_S if (fraction or 0) >= 1 else self._timeout)
            return True

        def read_out() -> None:
            for line in proc.stdout:
                heard(line)

        def read_err() -> None:
            for line in proc.stderr:
                if not heard(line):
                    errors.append(line)
        readers = [threading.Thread(target=fn, daemon=True, name="yt-dlp-pipe")
                   for fn in (read_out, read_err)]
        for t in readers:
            t.start()
        unhook = ctx.on_cancel(proc.kill)
        try:
            while True:
                try:
                    code = proc.wait(timeout=max(0.0, silent_past - time.monotonic()))
                    break
                except subprocess.TimeoutExpired as e:
                    if time.monotonic() < silent_past:
                        continue                    # it was heard meanwhile
                    proc.kill()
                    proc.wait()
                    raise ProviderError("youtube download timeout") from e
        finally:
            unhook()
            for t in readers:
                t.join()
        if ctx.cancelled.is_set():
            raise FetchCancelled("youtube download cancelled")
        return None if code == 0 else "".join(errors)

    # No line and no error here names the video, yt-dlp's own words included: a
    # log goes into a support bundle, and which upload a track was heard from
    # stays on this node (analysis_sources.provider_ref).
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
            err = self._download_run(args)
            if err is not None:
                lines = [ln for ln in err.splitlines() if ln.strip()]
                detail = lines[-1].replace(video_id, "the video")[-300:] if lines else ""
                if "No supported JavaScript runtime" in err:
                    detail += " (yt-dlp found no JS runtime — install deno)"
                if _STALE_BUILD_RE.search(err):
                    # How YouTube tells us our yt-dlp no longer speaks its
                    # protocol (2026-08-18: every download 403'd on a stable
                    # build). Asking costs this track nothing — it already
                    # failed — and the refresh is rate-limited upstream.
                    from . import service
                    service.request_ytdlp_refresh()
                raise ProviderError(f"youtube download failed: {detail}")
            flacs = glob.glob(os.path.join(tmp, "*.flac"))
            if not flacs:
                raise ProviderError("youtube: the download holds no audio")
            with open(flacs[0], "rb") as f:
                data = f.read()
        logger.info("youtube fetch ok: %d KiB FLAC", len(data) // 1024)
        # FLAC container, but a lossy source — lossless=False for provenance.
        return FetchedAudio(data=data, mime="audio/flac", lossless=False)
