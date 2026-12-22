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

from . import video_title as vt
from . import ytdlp_release
from .base import (FetchCancelled, FetchedAudio, ProviderError, ProviderManifest,
                   ProviderUnavailable, Refused, ResolvedSource, StreamProvider, TrackQuery,
                   attested_lengths, fetching, fits_length, length_offset, norm_key)

logger = logging.getLogger(__name__)


# A download that dies on the signed URL — the failure shape of a yt-dlp that
# has fallen behind YouTube. Deliberately narrow: "video unavailable", geo
# blocks and no-match errors say something about the TRACK, not about us.
_STALE_BUILD_RE = re.compile(r"HTTP Error 403|nsig|signature", re.I)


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
    # Distinct tracks of one album a channel must carry before its uploads
    # count as that album's rip. One length-exact title match is a coincidence
    # a generic title ("Sleep") can produce; two on the same tracklist is a
    # rip. Raising it costs whole 2-track albums, lowering it buys guesses.
    ALBUM_CONSENSUS = 2
    # How near, in seconds, a listing must be that could as well be another
    # performance: one of a concert's songs that does not say so, a performed
    # work's on the page of its composer
    SAME_PERFORMANCE_S = 3.0

    def fetch(self, query: TrackQuery) -> FetchedAudio:
        return self._download(self._resolve(query).source_id)

    def _resolve(self, query: TrackQuery) -> ResolvedSource:
        """Pick the best video for ONE track, on the channel gate alone. A
        single track carries no album to corroborate an unattested upload
        against, so the consensus tier is out of reach here — resolve_batch is
        where a tracklist earns it."""
        asked, cands = vt.Asked.of(query), self._flat_search(self._search(query))
        try:
            return self._pick(asked, cands, {})
        except Refused:
            alternate = self._alternate(query)
            if not alternate:
                raise
        seen = {c["id"] for c in cands}
        return self._pick(asked, cands + [c for c in self._flat_search(alternate) if c["id"] not in seen], {})

    def resolve_batch(self, queries: list, wanted: list) -> list:
        """Resolve the `wanted` indices of `queries`; the rest of the list is
        the albums those tracks sit on — evidence for the consensus tier, never
        work of its own. Returns a list parallel to `wanted`: ResolvedSource,
        None (no match) or a ProviderUnavailable (no answer — not a miss).

        What one row's search found answers its album's other rows too:
        YouTube returns an album's uploads to whichever of its tracks is asked.

        Lazy on purpose, in rounds, each only for what the one before left
        without a source, or with one in doubt: the wanted rows' own searches;
        the artist's first alternate name; the other rows of their albums, so
        that a lone click still reaches the consensus tier; and once more with
        the album's name, for a title that names nothing on its own ("Peace",
        "Section I")."""
        found: dict = {}                # index -> {video id: candidate} its searches returned
        silent: dict = {}               # index -> the ProviderUnavailable a search of its raised
        results: dict = dict.fromkeys(wanted)
        in_doubt: set = set()           # rows whose pick waits for the album's other rows
        rows: dict = {}                 # album -> its rows; a row with no album is an album of its own

        def shelf(i: int):
            return queries[i].album_id or i
        for i in range(len(queries)):
            rows.setdefault(shelf(i), []).append(i)

        def ask(searches: dict) -> None:
            for i, cs in zip(searches, self._search_all(list(searches.values()))):
                if isinstance(cs, ProviderUnavailable):
                    silent[i] = cs
                else:
                    found.setdefault(i, {}).update((c["id"], c) for c in cs)

        def settle() -> list:
            """Pick for every row still without a source; the rows left."""
            left, albums = [i for i, r in results.items() if r is None], {}
            for i in left:
                on = shelf(i)
                if on not in albums:
                    pool = {v: {**c, "neighbour": True} for j in rows[on] for v, c in found.get(j, {}).items()}
                    asked, trusted = self._album([queries[j] for j in rows[on]], list(pool.values()))
                    albums[on] = pool, dict(zip(rows[on], asked)), trusted
                pool, asked, trusted = albums[on]
                cands = list({**pool, **found.get(i, {})}.values())
                try:
                    picked = self._pick(asked[i], cands, trusted)
                except Refused:
                    continue
                # Rows still to be asked may hold a nearer listing, or say
                # whether this album is a concert: a pick in doubt waits
                if all(j in found or j in silent for j in rows[on]) or not self._in_doubt(asked[i], cands, picked):
                    results[i] = picked
                else:
                    in_doubt.add(i)
            return [i for i in left if results[i] is None]

        ask({i: self._search(queries[i]) for i in results})
        left = settle()
        # A search that gets no answer now would get none under another name
        alternates = {i: self._alternate(queries[i]) for i in left if i not in silent and i not in in_doubt}
        alternates = {i: search for i, search in alternates.items() if search}
        if alternates:
            ask(alternates)
            left = settle()
        rest = {j: self._search(queries[j]) for on in dict.fromkeys(map(shelf, left)) for j in rows[on]
                if j not in results}
        if rest:
            ask(rest)
            left = settle()
        again = {i: self._search(queries[i], album=True) for i in left if queries[i].album_id and i not in silent
                 and vt.run(vt.words(queries[i].title), vt.key(queries[i].album)) is None}
        if again:
            ask(again)
            settle()
        # A row left without a source while a search of its album had no answer
        # is not known to be nowhere
        return [results[i] or next((silent[j] for j in (i, *rows[shelf(i)]) if j in silent), None) for i in wanted]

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

    def _album(self, queries: list, cands: list) -> tuple:
        """One album read whole, off its rows and every candidate their
        searches found: the rows as listings are read against them, and the
        channels that carry it — `{channel key: the share of the rows it
        carries at their length}`.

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
        keys = [vt.key(q.title) for q in queries]
        titles = frozenset(keys)
        takes = self._borne_out([vt.Asked.of(q, siblings=titles) for q in queries], cands)
        asked = [vt.Asked.of(q, takes, titles, [w for j, k in enumerate(keys) if j != n and k == keys[n]
                                               for w in attested_lengths(queries[j])]) for n, q in enumerate(queries)]
        votes: dict = {}                            # channel -> {row: how far its listing's length is}
        for n, a in enumerate(asked):
            for c in cands:
                if self._stands(a, c, own=False)[0] and not self._of_another(a, c["channel"]):
                    rows = votes.setdefault(norm_key(c["channel"]), {})
                    rows[n] = min(rows.get(n, 1.0), length_offset(a.query, c["duration"]) or 0.0)
        return asked, {ch: sum(off <= 0.3 for off in rows.values()) / len(queries)
                       for ch, rows in votes.items() if len(rows) >= self.ALBUM_CONSENSUS}

    def _borne_out(self, asked: list, cands: list) -> frozenset:
        """The words for another take that are the album's own: those of its
        title its uploads bear out, and those they say where the title does
        not. "At Folsom Prison" is listed "(Live at …)" on the artist's own
        channel; "Live Through This" is a studio album. Each row counts for the
        listing nearest its length — a studio album's concerts stand beside the
        album itself, seldom nearer."""
        plain, said = 0, {}
        for a in asked:
            nearest: dict = {}                      # take ("" = none) -> the offset of its closest listing
            for c in cands:
                off = length_offset(a.query, c["duration"])
                if off is None or off > 1 or not self._named(a, c) \
                        or a.names(c["title"], c["channel"], True, off) < vt.AMONG:
                    continue
                own = {t for t, n in a.read(c["title"]).takes.items() if n > a.own_takes[t]}
                for take in own or {""}:
                    nearest[take] = min(off, nearest.get(take, off))
            none = nearest.pop("", None)
            if none is not None and none > 0.3:     # another recording under the title, as likely as not
                none = None
            if none is not None and none <= min(nearest.values(), default=none):
                plain += 1
            for take, off in nearest.items():
                if none is None or off <= none:
                    said[take] = said.get(take, 0) + 1
        titled = {t for t in vt.takes(vt.folded(asked[0].query.album))
                  if t not in vt.EVENING or plain <= said.get(t, 0)}
        takes = titled | {t for t, n in said.items() if n > plain and n >= max(self.ALBUM_CONSENSUS, len(asked) / 2)}
        # An evening is told in any of its words: "Unplugged" is "live", with a date
        return frozenset(takes if takes.isdisjoint(vt.EVENING) else takes | vt.EVENING)

    @staticmethod
    def _of_another(asked: vt.Asked, channel: str) -> bool:
        """Whether a channel is YouTube's own page ("<Artist> - Topic") of
        somebody the credit does not name: his reading of the album, title for
        title (Erik Hall's Music for 18 Musicians), never a rip of it. A name
        in another script than ours says nothing: 大貫妙子 is "Taeko Ohnuki -
        Topic"."""
        name = vt.key(re.sub(r"\s*-\s*topic\s*$", "", vt.folded(channel)))
        if name == vt.key(channel) or name == "release":        # YouTube's page of no artist
            return False
        return (name.isascii() and vt.key(asked.query.artist).isascii()
                and not any(g in name or name in g for g in asked.gates))

    @staticmethod
    def _named(asked: vt.Asked, c: dict) -> bool:
        """The artist gate, on the CHANNEL: YouTube full-text search returns
        wrong-artist covers and same-title different songs for obscure artists;
        with duration-dominant scoring one of those would win and stream the
        WRONG recording (often not even downloadable — "video not available").
        The reliable artist signal is the channel — official "<Artist> - Topic"
        Art Tracks, VEVO, or the artist's own channel — NOT the title (covers
        name the original artist in their title, e.g. a "Duo Diamanti" upload
        titled "Musica Nuda - Lunedì"). Any MB-canonical alternate satisfies the
        gate. Where the credit names PERFORMERS they are admitted too: a work is
        issued under its composer as readily as under the ensemble playing it."""
        if not asked.gates:
            return True
        # A name run together ("BoyzIIMenVEVO") has no word to read
        q, spelt, plain = asked.query, vt.key(c["channel"]), norm_key(c["channel"])
        return any(g in spelt for g in asked.gates) or any(
            n in plain for n in map(norm_key, (q.artist, *q.artist_alts, *q.performers)) if n)

    @staticmethod
    def _artists_own(asked: vt.Asked, c: dict) -> bool:
        """Whether the channel is the artist's own — his name and nothing
        else — where the gate admits any that carries it."""
        name = vt.key(c["channel"])
        return name in asked.gates or re.sub(r"(topic|vevo|official|channel|music|tv)+$", "", name) in asked.gates

    def _stands(self, asked: vt.Asked, c: dict, own: bool) -> tuple:
        """(how its title names the track, its place in line): whether a
        candidate is the track's recording as far as its listing says — it
        names the work and no other take of it, at a length the catalog
        attests. The first is 0 where it does not stand; the second is 0 but
        on an album that is an evening, where a listing that says so comes
        before one that names another evening (1) or none (2), and those only
        where the length is ours."""
        if not (own or c["duration"]) or not fits_length(asked.query, c["duration"]):
            return 0, 0
        # Two tracks of one title on one album (Fratres, twice on Tabula Rasa):
        # a listing is the one's whose length it is nearer, a second or two
        # of rounding aside
        lens = attested_lengths(asked.query)
        if c["duration"] and lens and any(abs(c["duration"] - t) + 2 < min(abs(c["duration"] - w) for w in lens)
                                          for t in asked.twins):
            return 0, 0
        off = length_offset(asked.query, c["duration"])
        how = asked.names(c["title"], c["channel"], own, off, not c.get("neighbour"))
        if not how or asked.foreign_takes(c["title"]):
            return 0, 0
        claim = asked.bracket(c["title"])
        if claim == "unexplained" or claim and not asked.evening:
            return 0, 0
        if not asked.evening:
            # A composer's page holds every ensemble's reading of the work
            by_another = asked.query.performers and not any(
                norm_key(p) in norm_key(c["channel"]) for p in asked.query.performers)
            return (0, 0) if by_another and not self._to_the_second(asked, c) else (how, 0)
        line = 1 if claim else 2 if vt.EVENING.isdisjoint(asked.read(c["title"]).takes) else 0
        return (0, 0) if line and not self._to_the_second(asked, c) else (how, line)

    def _to_the_second(self, asked: vt.Asked, c: dict) -> bool:
        return bool(c["duration"]) and any(abs(c["duration"] - w) <= self.SAME_PERFORMANCE_S
                                           for w in attested_lengths(asked.query))

    def _in_doubt(self, asked: vt.Asked, cands: list, picked: ResolvedSource) -> bool:
        """Whether the album's other rows may yet better a pick: its length is
        only roughly ours, the album's title says it is a concert and the
        listing does not, or a listing of the other kind — a concert's against
        a studio's — is as close."""
        def evening(c: dict) -> bool:
            return not vt.EVENING.isdisjoint(asked.read(c["title"]).takes)
        off = length_offset(asked.query, picked.duration)
        if off is None:
            return False
        kind = next(evening(c) for c in cands if c["id"] == picked.source_id)
        return (off > 0.3 or not kind and not vt.EVENING.isdisjoint(vt.takes(vt.folded(asked.query.album)))
                or any(evening(c) != kind and self._named(asked, c)
                       and (other := length_offset(asked.query, c["duration"])) is not None
                       and other <= off + 0.15 and asked.names(c["title"], c["channel"], True, other) >= vt.AMONG
                       and asked.foreign_takes(c["title"]) <= vt.EVENING for c in cands))

    def _pick(self, asked: vt.Asked, cands: list, trusted: dict) -> ResolvedSource:
        """Choose the source among one track's candidates. `trusted` = channels
        this track's album has vouched for (empty for a lone track)."""
        query, search = asked.query, self._search(asked.query)
        if not cands:
            logger.debug("youtube: no results for %r", search)
            raise Refused("not_found", "youtube: no results")
        fit = []                                    # (its place in line, how it names the track, candidate)
        for c in cands:
            # The channel's name says whose uploads these are, never which: an
            # artist's own channel holds his concerts and every other album at
            # the same few lengths. The listing itself must stand for the track.
            own = self._named(asked, c)
            # No channel of the artist's may carry the recording, but this
            # track's ALBUM may have vouched for one (_album): a channel holding
            # the tracklist under its own titles at its own lengths. Its upload
            # for this track is admissible — under the same test.
            # Corroborated, never merely plausible: with `trusted` empty (a lone
            # track, or an album that vouched for nobody) this tier does not
            # exist and the resolve fails instead of guessing.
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
            if not own and (query.performers or norm_key(c["channel"]) not in trusted):
                continue
            how, line = self._stands(asked, c, own)
            if how:
                # A title that says nothing comes last, whoever's channel; the
                # artist's before the album's; a title that names the work
                # before one only spelt like it
                fit.append(((line, how == vt.MUTE, not own, how < vt.AMONG), how, c))
        if not fit:
            matched = [c for c in cands if self._named(asked, c)]
            logger.debug("youtube: no match for %r: %d of %d listings on a channel of the artist's",
                         search, len(matched), len(cands))
            raise Refused("no_match", self._why_not(query, matched))
        first = min(place for place, _how, _c in fit)
        _score, best = max(((self._score(asked, c, how, trusted), c) for place, how, c in fit if place == first),
                           key=lambda scored: scored[0])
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

    def _score(self, asked: vt.Asked, c: dict, how: int, trusted: dict) -> float:
        # Every candidate here stands for the track. Length orders them, the closest verified listing first, one
        # with no length last. Among near-equal ones whose upload it is
        # decides: the artist's own channel, not one that merely carries the
        # name ("ArchiveOfTheCure"), and the channel that holds most of the
        # album, so an album comes from one transfer; and a title that says the
        # work and no more. A censored edit is taken only where nothing else is.
        s = 0.0
        off = length_offset(asked.query, c["duration"])
        if off is not None:
            s += 100 - off * 40
        if self._artists_own(asked, c):
            s += 10
        if how == vt.ALONE:
            s += 10
        s += 20 * trusted.get(norm_key(c["channel"]), 0.0)
        if "clean" in vt.words(c["title"]) and "clean" not in asked.words:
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
