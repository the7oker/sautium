"""Place the owner's imported scrobbles on canonical tracks (the Last.fm and
ListenBrainz histories).

lastfm_history and listenbrainz_history fill the waiting room
(`pending_scrobbles`, enter_waiting_room) with raw strings, each row under
the source that brought it; this module places them, the same rules for
both. A scrobble becomes a listen only on a CANONICAL track — an owned
file's, or a slot MusicBrainz minted — whose length is known:

  A′ bind by recording: a ListenBrainz listen whose recording MBID (the
     client's, else ListenBrainz's mapping) is a recording a track here
     already carries binds to that track when its title folds to the track's.
     The MBID points at what this node holds; it names nothing;
  A  bind to a track this node already has: the name-derived track UUID of the
     scrobble's title and artist, or of their decoration-free forms, names an
     owned or minted track. A joined credit ("A & B") is read as a file's tag
     artist is (_Credits), in every stage;
  B  resolve the artist name against MusicBrainz from the waiting scrobbles'
     evidence — the heard track titles and album titles must overlap the
     candidate's catalogue. It is the owned canon's anchor with heard albums in
     place of owned ones; the scrobbles' artist MBIDs only break ties (Last.fm's
     and ListenBrainz's mapper match them from the same names, a client's may
     be anything — never anchors);
  C  mint the resolved artist's discography (discography.sync_artist_discography,
     its gates and "fully timed editions only" unchanged);
  D  bind through the artist's MB catalogue: a scrobble title matched against
     every track and recording name credited to the artist — edition
     decorations like "2011 Remaster" live there — gives the recording, and the
     recording the local track; a scrobble's recording MBID ranks first,
     only among the resolved artist's own recordings;
  E  write the listens (under the waiting row's source; the seconds listened
     are the track's length — the service only knows the scrobble rule was
     met) and let the waiting rows go.

What cannot be placed waits — a name MusicBrainz does not know, a recording
nothing minted (a standalone single, a compilation, a live record) — and is
tried again when something changes for it: new scrobbles for the name, a slice
for it or for an artist it names, a dump, a mint of its artist. What
MusicBrainz is asked for is no work left: its answer wakes the pass that goes
on with it. A scan or a sync can bring any track, so
it re-runs A over everything. No timer: one consumer thread wakes on events —
and places nothing while an import session runs (it reads pages newest first;
a pass and its reading never overlap); names and artists are decided and
minted in random order, never most-scrobbled first.

Nothing a service says names an entity: an MBID it carries only points at a
recording or artist MusicBrainz's own data, or this node, already holds.
"""

import hashlib
import json
import logging
import math
import re
import threading
from collections import Counter, defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from psycopg2.extras import RealDictCursor, execute_values

import mb_answers
from canon import algo_pass
from db_pool import db_execute, db_query, db_query_one, transaction
from discography import _MB_SOURCE_COVERS_SQL
from play_stats import LISTENS_LOCK_KEY, SAME_LISTEN_S, refresh_play_stats, same_listen
from sql_queries import ARTIST_VARIOUS, best_rip_order
from uuid_utils import artist_uuid, track_uuid

logger = logging.getLogger(__name__)

_BIND_CHUNK = 2000        # waiting scrobbles read and bound per transaction
# The bytes of an artist and a title pending_scrobbles' key holds: an index
# row is 2,704 at most, the listen's time and the row's own frame among them.
_KEY_BYTES = 2600
_RESOLVE_PER_PASS = 200   # artist names decided per pass
_MINT_PER_PASS = 25       # discographies minted per pass
# Titles that name a place on a record rather than a song — evidence from them
# would fit any artist's catalogue.
_STOP_TITLES = frozenset({"intro", "outro", "interlude", "untitled", "skit", "hidden track",
                          "bonus track", "prelude", "reprise", "instrumental"})
_FEAT = re.compile(r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s[^\)\]]*[\)\]]",
                   re.IGNORECASE)
# The cut a store or a radio label names, not another performance: "(Radio
# Edit)", "- Single Version", "(Original Mix)".
_VERSION = re.compile(
    r"\s*(?:[\(\[]\s*(?:single|radio|album|lp|original)\s+(?:version|edit|mix)\s*[\)\]]"
    r"|[-–—]\s*(?:single|radio|album|lp|original)\s+(?:version|edit|mix)\s*$)",
    re.IGNORECASE)
# What a store or a compilation writes after the title of the same recording:
# "(as originally performed by Visage)", "Rip It Up-1956", "Nature Boy (1972)".
_ANNOTATION = re.compile(
    r"\s*[\(\[]\s*as\s+(?:originally\s+)?(?:performed|made\s+famous)\s+by\s[^\)\]]*[\)\]]\s*$"
    r"|\s*(?:[-–—]\s*|\(\s*)(?:19|20)\d\d\s*\)?\s*$",
    re.IGNORECASE)
# Where a store says the song was heard: "(From the Motion Picture …)".
_FROM = re.compile(r"\s*[\(\[]\s*from\s[^\)\]]*[\)\]]", re.IGNORECASE)
# How alike two titles are for one to be the other misspelt or a word longer,
# where an MBID already names the song (_one_song). Of 812 listens of a real
# history whose MBID MusicBrainz knows, 13 (ten songs) named their song under
# a title the forms miss, none another song; those compared so score 0.87 up.
_ALIKE = 0.85
# The key a title is compared by: lowered, unaccented, apostrophes dropped,
# every other run of non-alphanumerics one space — "Don’t Go" is "dont go",
# "Ma dernière" is "ma derniere". Computed in SQL on both sides: PostgreSQL's
# unaccent folds ø, æ, ß and ё, which a Unicode decomposition does not.
_TITLE_KEY_SQL = ("btrim(regexp_replace(regexp_replace(lower(public.f_unaccent({x})), "
                  "'[''’‘ʼ`´]', '', 'g'), '[^[:alnum:]]+', ' ', 'g'))")
# When a name (`n`, pending_scrobble_artists) is due another decision — stage
# B: never tried, touched since (new scrobbles, a slice of an artist it names:
# mb_slice_client._wake_naming), a slice of its own or a dump since — or, its artist
# resolved (`a`, artists), another placement try — stage D: never tried, new
# scrobbles, a mint since. The stages select by them and waiting_breakdown
# counts by them, so "still being placed" is what the resolver will do.
_B_DUE_SQL = """(n.checked_at IS NULL OR n.checked_at < n.touched_at
                 OR EXISTS (SELECT 1 FROM mb_slice_fetches f
                             WHERE f.name_key = n.name_key AND f.fetched_at > n.checked_at)
                 OR n.checked_at < (SELECT updated_at FROM user_settings
                                     WHERE key = 'musicbrainz.db_version'))"""
_D_DUE_SQL = """(n.checked_at IS NULL OR n.checked_at < n.touched_at
                 OR n.checked_at < a.last_album_sync)"""
# MB's special-purpose artists — [unknown], [traditional], Various Artists —
# credit every record on Earth; a name that is one of them places nothing.
_SPECIAL = re.compile(r"^\[.*\]$")
_VARIOUS = frozenset({"various artists", "various", "va", "various artist"})

# A track this node holds, with its lengths: the best rip's (a file here
# first — its id rides the listen; a copy held at an HQPlayer lends its
# length and no id), or each slot's.
_TRACK_LENGTHS_SQL = f"""
    SELECT t.id::text AS track_id, f.id AS media_file_id, f.duration_seconds,
           at.length_ms, al.title AS album_title
      FROM tracks t
      LEFT JOIN LATERAL (
          SELECT x.id, x.duration_seconds FROM (
              SELECT mf.id, mf.duration_seconds, mf.is_lossless, mf.sample_rate,
                     mf.bit_depth, 0 AS held
                FROM media_files mf
               WHERE mf.track_id = t.id AND mf.duration_seconds > 0
              UNION ALL
              SELECT NULL::int, hf.duration_seconds, hf.is_lossless, hf.sample_rate,
                     hf.bit_depth, 1
                FROM hqp_library_files hf
               WHERE hf.track_id = t.id AND hf.duration_seconds > 0) x
           ORDER BY x.held, {best_rip_order('x')} LIMIT 1) f ON TRUE
      LEFT JOIN album_tracks at ON at.track_id = t.id AND at.length_ms > 0
      LEFT JOIN albums al ON al.id = at.album_id
     WHERE t.id = ANY(CAST(%(ids)s AS uuid[]))
       AND (f.duration_seconds IS NOT NULL OR at.track_id IS NOT NULL)
"""

Row = Dict[str, Any]


# --------------------------------------------------------------------------
# Name and title forms
# --------------------------------------------------------------------------

def _title_variants(title: str) -> List[str]:
    """The title as scrobbled, then without a "(feat. …)" credit, without an
    edition marker ("- 2011 Remaster"), without a version tag ("- Radio
    Edit"), without a store's annotation ("(as originally performed by …)",
    "-1956") — the most precise form first. A live, acoustic or remixed take
    is another recording and keeps its word."""
    from discography import split_edition
    out: List[str] = []

    def add(v: str) -> None:
        v = v.strip()
        if v and v not in out:
            out.append(v)

    for t in (title, _FEAT.sub("", title)):
        add(t)
        add(split_edition(t)[0])
        add(_VERSION.sub("", t))
        add(split_edition(_VERSION.sub("", t))[0])
    for t in list(out):
        add(_ANNOTATION.sub("", t))
    return out


class _Credits:
    """The names a scrobbled credit is read by: the one place this module reads
    one, by the rule a file's tag artist is read by
    (canon.occurrence._ArtistReading) — where a word joins two ("A feat. B",
    "A vs. B") its first name, as canon.split cuts a file's, a name
    MusicBrainz registers around the word whole ("Boy Meets Girl"); at an "&" or a
    comma whole where MusicBrainz registers it so ("Simon & Garfunkel"), else
    its first part where MusicBrainz knows every part, else as spelt. A
    track's id is made of its title and that name, so a scrobble of "A & B"
    names the track a file tagged so is on: no guess. On a node fed by slices
    the parts are what the slices here hold, as MusicBrainz's answers bear
    them out; no slice is asked for a part — the pool is asked for the
    artists owned and heard as it is, which most first parts are, and each
    slice names whom its artist is credited with. One object per pass, each
    credit read once. While a dump is loaded (`loading`) MusicBrainz's tables
    are locked for minutes, and a pass would hold the listens lock as long:
    only the words are cut, and the names are due again when the load ends."""

    def __init__(self, loading: bool = False) -> None:
        from canon.occurrence import _ArtistReading
        self._loading = loading
        self._reading = _ArtistReading()
        self._read: Dict[Tuple[str, bool], Tuple[List[str], Set[Tuple[str, str]]]] = {}

    def names(self, credit: str, covered: bool = True) -> Tuple[List[str], Set[Tuple[str, str]]]:
        """(the credit as scrobbled, then each shorter name it is cut to — the
        last is the one it is read as; the answers of MusicBrainz's still
        lacked to read further, empty once it is read). Before MusicBrainz's
        rows were asked for the name (not `covered`) nobody knows whether an
        "&" is a band's own: only the words are cut."""
        from canon.identity import _clean_artist_name
        from canon.occurrence import _Wait
        covered = covered and not self._loading
        if (credit, covered) not in self._read:
            name = _clean_artist_name(credit) or credit
            names, lacking = [credit] + [name] * (name != credit), set()
            self._reading.call_asks = set()
            try:
                while (head := self._head(name, covered)) != name:
                    names.append(head)
                    name = head
            except _Wait:
                lacking = self._reading.call_asks
            self._read[(credit, covered)] = names, lacking
        return self._read[(credit, covered)]

    def _head(self, name: str, covered: bool) -> str:
        from canon.content import _COLLAB_RE
        from canon.split import detect_compound_type
        joined = detect_compound_type(
            name, (lambda _names: ()) if self._loading else self._reading._registered)
        if joined:
            return joined[2][0]
        if not covered or not _COLLAB_RE.search(name):
            return name
        return self._reading._cut(name)[0]


def _title_keys(titles: Iterable[str]) -> Dict[str, List[str]]:
    """title → the keys an MB track or recording name may carry for it: every
    variant's _TITLE_KEY_SQL, the most precise first. One query for them all."""
    variants = {t: _title_variants(t) for t in set(titles)}
    wanted = sorted({v for vs in variants.values() for v in vs})
    key_of = {r["v"]: r["k"] for r in db_query(
        f"SELECT v, {_TITLE_KEY_SQL.format(x='v')} AS k FROM unnest(CAST(%(v)s AS text[])) v",
        {"v": wanted})} if wanted else {}
    out: Dict[str, List[str]] = {}
    for t, vs in variants.items():
        keys: List[str] = []
        for v in vs:
            k = key_of.get(v)
            if k and k not in keys:
                keys.append(k)
        out[t] = keys
    return out


def _unplaceable(name_key: str) -> bool:
    return name_key in _VARIOUS or bool(_SPECIAL.match(name_key))


# --------------------------------------------------------------------------
# The waiting room, the lengths, the listens
# --------------------------------------------------------------------------

def _pending(cur, name_keys: Optional[List[str]], after: Optional[Tuple]) -> List[Row]:
    """The next chunk of waiting scrobbles — of `name_keys`, or of all — newest
    first, after the keyset position `after` (the last row of the previous
    chunk: bound rows leave, so the position is what moves the reading on)."""
    cur.execute(f"""
        SELECT played_at, artist, title, album, name_key, artist_mbid::text AS artist_mbid,
               album_mbid::text AS album_mbid, track_mbid::text AS track_mbid,
               recording_mbid::text AS recording_mbid, source::text AS source
          FROM pending_scrobbles
         WHERE {'name_key = ANY(%(names)s)' if name_keys is not None else 'TRUE'}
           AND (%(p)s::timestamptz IS NULL OR (played_at, artist, title) < (%(p)s, %(a)s, %(t)s))
         ORDER BY played_at DESC, artist DESC, title DESC
         LIMIT %(lim)s""",
        {"names": name_keys, "p": after[0] if after else None, "a": after[1] if after else None,
         "t": after[2] if after else None, "lim": _BIND_CHUNK})
    return cur.fetchall()


def _chunks(name_keys: Optional[List[str]], locked: bool = True):
    """(cursor, rows) for every chunk of the waiting scrobbles of `name_keys`,
    each in its own transaction — under the listens lock, unless a read-only
    report walks them beside a working resolver."""
    after = None
    while True:
        with transaction(RealDictCursor) as cur:
            if locked:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
            rows = _pending(cur, name_keys, after)
            if not rows:
                return
            yield cur, rows
        if len(rows) < _BIND_CHUNK:
            return
        last = rows[-1]
        after = (last["played_at"], last["artist"], last["title"])


def _track_lengths(cur, track_ids: Iterable[str]) -> Dict[str, Row]:
    """track id → {media_file_id, file_seconds, slots: [(album title, seconds)]}
    for the tracks this node can place a listen on."""
    ids = sorted(set(track_ids))
    out: Dict[str, Row] = {}
    if not ids:
        return out
    cur.execute(_TRACK_LENGTHS_SQL, {"ids": ids})
    for r in cur.fetchall():
        e = out.setdefault(r["track_id"], {"media_file_id": r["media_file_id"],
                                           "file_seconds": r["duration_seconds"], "slots": []})
        if r["length_ms"]:
            e["slots"].append((r["album_title"], r["length_ms"] / 1000.0))
    return out


def _seconds(entry: Row, album: Optional[str]) -> Optional[float]:
    """The length a scrobble of this track stands for: the owned rip's, else
    the slot on the scrobbled album, else the length most of its slots agree on."""
    from discography import release_match_key
    if entry["file_seconds"]:
        return float(entry["file_seconds"])
    slots = entry["slots"]
    if not slots:
        return None
    key = release_match_key(album) if album else ""
    for title, seconds in slots:
        if key and release_match_key(title or "") == key:
            return seconds
    return Counter(s for _, s in slots).most_common(1)[0][0]


def _commit_binds(cur, binds: List[Row]) -> List[datetime]:
    """Write placed scrobbles as listens and release their waiting rows;
    returns the starts of the listens written. Two
    scrobbles of one play (two scrobblers reporting it, or the play in both
    histories) become one listen, under the earlier row's source; a record of
    the same listen already here — native, or placed from either import —
    wins (play_stats.same_listen)."""
    if not binds:
        return []
    binds = sorted(binds, key=lambda b: b["played_at"])
    kept: List[Row] = []
    for b in binds:
        if kept and (b["played_at"] - kept[-1]["played_at"]).total_seconds() <= SAME_LISTEN_S:
            continue
        kept.append(b)
    rows = execute_values(cur, f"""
        INSERT INTO listening_history (media_file_id, track_id, started_at, ended_at,
                                       duration_listened, percent_listened, completed,
                                       skipped, source)
        SELECT v.media_file_id, v.track_id, v.played_at,
               v.played_at + v.seconds * interval '1 second', v.seconds, NULL, TRUE, FALSE, v.source
          FROM (VALUES %s) AS v(media_file_id, track_id, played_at, seconds, source)
         WHERE NOT EXISTS (SELECT 1 FROM listening_history h
                            WHERE {same_listen('h', 'v.played_at')})
        RETURNING track_id::text AS track_id, started_at""",
        [(b["media_file_id"], b["track_id"], b["played_at"], round(b["seconds"], 2), b["source"])
         for b in kept],
        template="(%s::int, %s::uuid, %s::timestamptz, %s::numeric, %s::listen_source)", fetch=True)
    execute_values(cur, """
        DELETE FROM pending_scrobbles p USING (VALUES %s) AS v(played_at, artist, title)
         WHERE p.played_at = v.played_at AND p.artist = v.artist AND p.title = v.title""",
        [(b["played_at"], b["artist"], b["title"]) for b in binds],
        template="(%s::timestamptz, %s, %s)")
    refresh_play_stats(cur, sorted({r["track_id"] for r in rows}))
    return [r["started_at"] for r in rows]


def _keyed(artist: str, title: str) -> Tuple[str, str]:
    """A listen's names as the waiting room's key holds them (_KEY_BYTES):
    whole wherever the two fit, else each cut to half of it. A function of the
    names alone, so the listen read again is the row that waits."""
    if len(artist.encode()) + len(title.encode()) <= _KEY_BYTES:
        return artist, title
    return tuple(v.encode()[:_KEY_BYTES // 2].decode(errors="ignore").rstrip() for v in (artist, title))


def enter_waiting_room(cur, items: List[Row], source: str) -> List[str]:
    """One page of an import's scrobbles into the waiting room, under
    `source` — their names, then the scrobbles no record here already holds
    (play_stats.same_listen: a native listen, or one either import placed);
    a row of the same key already waiting keeps the source that brought it.
    Each item: played_at, artist, title, album and the MBID hints
    (artist_mbid, album_mbid, track_mbid, recording_mbid — None where the
    service has none). Called under the listens lock; returns the name keys
    that received scrobbles."""
    from lastfm_history import name_key
    keyed = []
    for i in items:
        artist, title = _keyed(i["artist"], i["title"])
        keyed.append(dict(i, artist=artist, title=title, name_key=name_key(artist)))
    names = sorted({i["name_key"] for i in keyed})
    if not names:
        return []
    execute_values(cur, "INSERT INTO pending_scrobble_artists (name_key) VALUES %s "
                        "ON CONFLICT DO NOTHING", [(n,) for n in names])
    rows = execute_values(cur, f"""
        INSERT INTO pending_scrobbles (played_at, artist, title, album, name_key, artist_mbid,
                                       album_mbid, track_mbid, recording_mbid, source)
        SELECT v.played_at, v.artist, v.title, v.album, v.name_key, v.artist_mbid,
               v.album_mbid, v.track_mbid, v.recording_mbid, v.source
          FROM (VALUES %s) AS v(played_at, artist, title, album, name_key, artist_mbid,
                                album_mbid, track_mbid, recording_mbid, source)
         WHERE NOT EXISTS (SELECT 1 FROM listening_history h
                            WHERE {same_listen('h', 'v.played_at')})
        ON CONFLICT DO NOTHING
        RETURNING name_key""",
        [(i["played_at"], i["artist"], i["title"], i["album"], i["name_key"], i.get("artist_mbid"),
          i.get("album_mbid"), i.get("track_mbid"), i.get("recording_mbid"), source) for i in keyed],
        template="(%s::timestamptz, %s, %s, %s, %s, %s::uuid, %s::uuid, %s::uuid, %s::uuid, "
                 "%s::listen_source)",
        fetch=True)
    touched = sorted({r[0] for r in rows})
    if touched:
        _lock_names(cur, touched)
        cur.execute("UPDATE pending_scrobble_artists SET touched_at = now() "
                    "WHERE name_key = ANY(%s)", (touched,))
    return touched


def _lock_names(cur, name_keys: List[str]) -> None:
    """The rows of these names, taken before a statement writes several of
    them: in the names' order, as the slice client takes them on a connection
    of its own (mb_slice_client._wake_naming), so the two never wait on each
    other."""
    cur.execute("SELECT 1 FROM pending_scrobble_artists WHERE name_key = ANY(%s) "
                "ORDER BY name_key FOR NO KEY UPDATE", (name_keys,))


def _drop_empty_names(cur) -> None:
    """The names no scrobble waits under any more go."""
    cur.execute("""
        WITH empty AS MATERIALIZED (
            SELECT n.name_key FROM pending_scrobble_artists n
             WHERE NOT EXISTS (SELECT 1 FROM pending_scrobbles p WHERE p.name_key = n.name_key)
             ORDER BY n.name_key FOR UPDATE)
        DELETE FROM pending_scrobble_artists n USING empty e WHERE n.name_key = e.name_key""")


# One removal of an imported history at a time: each stops both imports'
# sessions, holds their starts until it is done (stop(close=True), opened())
# and reopens the other; two at once would reopen a session the other is
# about to clear the bounds of
REMOVAL = threading.Lock()


def remove_source(cur, source: str) -> Dict[str, int]:
    """Delete one import's listens and waiting scrobbles, on a cursor holding
    the listens lock. The generated cards of the sittings its listens were in
    are derived again from what stays (a card is a projection of both
    imports' listens; a sitting may mix them) — no card elsewhere moves, and
    none appears where there was none; `sessions` counts the cards it led. The other import's watermark is cleared: a listen in
    both histories was kept under the source placed first, and the other's
    own copy of it was left out as that listen — its next sync reads its
    whole history again and brings those back. Returns the counts."""
    from playback.sessions import imported_sittings, rebuild_imported_sessions
    sittings = imported_sittings(cur, source)
    cur.execute("DELETE FROM listening_history WHERE source = %s RETURNING track_id::text", (source,))
    deleted = [r[0] for r in cur.fetchall()]
    tracks = sorted(set(deleted))
    refresh_play_stats(cur, tracks)
    cur.execute("DELETE FROM pending_scrobbles WHERE source = %s", (source,))
    waiting = cur.rowcount
    _drop_empty_names(cur)
    cur.execute("SELECT count(*) FROM listening_sessions WHERE source = %s::listen_source", (source,))
    sessions = cur.fetchone()[0]
    with cur.connection.cursor(cursor_factory=RealDictCursor) as dcur:
        rebuild_imported_sessions(dcur, spans=sittings)
    # The walk's bounds too: a session of the other running now ends with no
    # watermark (its close copies the cleared top), so nothing it was to skip
    # is taken as read; the caller reopens it (reopen()). An export the other
    # waits for stays: it is the whole history already
    if source == "lastfm":
        cur.execute("""UPDATE listenbrainz_import
                          SET watermark_at = NULL, walk_top_at = NULL, walk_cursor_at = NULL,
                              walk_fetched = 0""")
    else:
        cur.execute("""UPDATE lastfm_import
                          SET watermark_at = NULL, walk_top_at = NULL, walk_cursor_at = NULL,
                              walk_total = NULL, walk_fetched = 0""")
    return {"listens": len(deleted), "tracks": len(tracks), "sessions": sessions, "waiting": waiting}


def drop_echoes() -> int:
    """Waiting scrobbles a record of the same listen has reached since they
    were read (this node's own play, written after the walk passed it) are
    that listen already."""
    with transaction() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
        cur.execute(f"""DELETE FROM pending_scrobbles p
                         WHERE EXISTS (SELECT 1 FROM listening_history h
                                        WHERE {same_listen('h', 'p.played_at')})""")
        return cur.rowcount


# --------------------------------------------------------------------------
# A — tracks this node already has
# --------------------------------------------------------------------------

def _bind_by_recording(cur, rows: List[Row], names: Dict[str, List[str]]) -> List[Row]:
    """Stage A′: the rows whose recording MBID is a recording a track here
    already carries (_local_tracks), placed on that track when the row's
    title folds to the track's own AND its artist is one of the track's
    performers — by name (one the credit is read by, `names`)
    or by the row's artist MBID among theirs (the design session's Q4, 2026-12-05:
    a cover mapped to the original's recording, a same-titled song of another
    artist, never place a listen there; a composer is a credit, not a
    performer, and opens nothing). A wrong MBID a client sent never places a
    listen on another song. Rows A′ leaves go on to the stages after: the
    MBID alone mints nothing."""
    recs = sorted({r["recording_mbid"] for r in rows if r.get("recording_mbid")})
    if not recs:
        return []
    local = _local_tracks(cur, recs)
    track_ids = sorted({t for ts in local.values() for t in ts})
    if not track_ids:
        return []
    cur.execute("SELECT id::text AS id, title FROM tracks WHERE id = ANY(CAST(%(ids)s AS uuid[]))",
                {"ids": track_ids})
    titles = {r["id"]: r["title"] for r in cur.fetchall()}
    cur.execute("""SELECT ta.track_id::text AS track_id, a.id::text AS artist_id, a.name,
                          (SELECT array_agg(am.mbid::text) FROM artist_mbids am
                            WHERE am.artist_id = a.id) AS mbids
                     FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
                    WHERE ta.track_id = ANY(CAST(%(ids)s AS uuid[]))""", {"ids": track_ids})
    performers: Dict[str, Dict[str, set]] = {}
    for p in cur.fetchall():
        e = performers.setdefault(p["track_id"], {"names": set(), "mbids": set()})
        e["names"] |= {p["artist_id"], str(artist_uuid(p["name"]))}
        e["mbids"] |= set(p["mbids"] or ())

    def performed_by(r: Row, track_id: str) -> bool:
        e = performers.get(track_id)
        if e is None:
            return False
        return (any(str(artist_uuid(a)) in e["names"] for a in names[r["artist"]])
                or (r.get("artist_mbid") or "") in e["mbids"])

    track_keys = _mb_keys(titles.values())
    lengths = _track_lengths(cur, track_ids)
    row_keys = _title_keys(r["title"] for r in rows if r.get("recording_mbid") in local)
    binds = []
    for r in rows:
        for track_id in local.get(r.get("recording_mbid"), []):
            entry = lengths.get(track_id)
            seconds = _seconds(entry, r["album"]) if entry else None
            if (seconds and track_keys.get(titles.get(track_id)) in row_keys.get(r["title"], ())
                    and performed_by(r, track_id)):
                binds.append({**r, "track_id": track_id, "seconds": seconds,
                              "media_file_id": entry["media_file_id"]})
                break
    return binds


def _bind_known(cur, rows: List[Row], credits: _Credits) -> List[Row]:
    """Stages A′ and A over `rows`."""
    cur.execute(f"""SELECT n.name_key FROM unnest(CAST(%(n)s AS text[])) AS n(name_key)
                     WHERE {_MB_SOURCE_COVERS_SQL.format(name='n.name_key')}""",
                {"n": sorted({r["name_key"] for r in rows})})
    covered = {r["name_key"] for r in cur.fetchall()}
    names = {r["artist"]: credits.names(r["artist"], r["name_key"] in covered)[0] for r in rows}
    binds = _bind_by_recording(cur, rows, names)
    placed = {(b["played_at"], b["artist"], b["title"]) for b in binds}
    rows = [r for r in rows if (r["played_at"], r["artist"], r["title"]) not in placed]
    wanted = [[str(track_uuid(t, a)) for a in names[r["artist"]]
               for t in _title_variants(r["title"])] for r in rows]
    lengths = _track_lengths(cur, (u for us in wanted for u in us))
    for r, uuids in zip(rows, wanted):
        for u in uuids:
            entry = lengths.get(u)
            seconds = _seconds(entry, r["album"]) if entry else None
            if seconds:
                binds.append({**r, "track_id": u, "seconds": seconds,
                              "media_file_id": entry["media_file_id"]})
                break
    return binds


def bind_known(name_keys: Optional[List[str]] = None, loading: bool = False) -> List[datetime]:
    """Stages A′ and A over the waiting scrobbles of `name_keys` (all when None),
    `loading` while a dump is being loaded; returns the starts of the listens
    written."""
    credits = _Credits(loading)
    return [at for cur, rows in _chunks(name_keys)
            for at in _commit_binds(cur, _bind_known(cur, rows, credits))]


# --------------------------------------------------------------------------
# B — the artist, from the scrobbles' evidence
# --------------------------------------------------------------------------

def _evidence(name_keys: List[str]) -> Dict[str, Row]:
    return _evidence_of(db_query("""
        SELECT name_key, artist, title, album, artist_mbid::text AS artist_mbid
          FROM pending_scrobbles WHERE name_key = ANY(%(n)s)
    """, {"n": name_keys}))


def _evidence_of(rows: Iterable[Row]) -> Dict[str, Row]:
    """name_key → its scrobbles' title forms (compare key → title), the title
    and album keys, the credits carried, and Last.fm's artist MBIDs."""
    from discography import release_match_key
    rows = list(rows)
    keys = _title_keys(r["title"] for r in rows)
    out: Dict[str, Row] = {}
    for r in rows:
        e = out.setdefault(r["name_key"], {"forms": {}, "titles": set(), "albums": set(),
                                           "credits": Counter(), "hints": set()})
        e["credits"][r["artist"]] += 1
        if r["artist_mbid"]:
            e["hints"].add(r["artist_mbid"])
        key = r["title"].strip().lower()
        if key and key not in _STOP_TITLES:
            e["titles"].add(key)
            for f in keys[r["title"]]:
                e["forms"].setdefault(f, key)
        if r["album"]:
            k = release_match_key(r["album"])
            if k:
                e["albums"].add(k)
    return out


def _candidates(name: str) -> List[str]:
    """MB artist gids the name a credit is read as may denote — the phantom canon's
    deterministic set (name, &↔and↔+, MB punctuation, alias for non-compounds,
    unaccent) — minus MB's special-purpose artists."""
    from canon.match import phantom_candidate_gids
    gids = phantom_candidate_gids(name)
    if not gids:
        return []
    return [r["gid"] for r in db_query("""
        SELECT gid::text AS gid FROM mb_artist
         WHERE gid = ANY(%(g)s::uuid[])
           AND name !~ '^\\[.*\\]$' AND lower(name) <> 'various artists'
    """, {"g": gids})]


def _title_matches(gids: List[str], forms: List[str]) -> Dict[str, Dict[str, str]]:
    """gid → {key: a recording that carries it} for the track/recording names
    credited to it that are among `forms` — matched in SQL over the artist's
    credited catalogue, so a prolific artist's names never leave the
    database. The recording is what a node without the dump asks MusicBrainz
    about before the match counts (_confirmed_decision)."""
    out: Dict[str, Dict[str, str]] = defaultdict(dict)
    if not gids or not forms:
        return out
    t_key, r_key = _TITLE_KEY_SQL.format(x="t.name"), _TITLE_KEY_SQL.format(x="r.name")
    for r in db_query(f"""
        WITH cand AS (SELECT id, gid FROM mb_artist WHERE gid = ANY(%(g)s::uuid[])),
             cred AS (SELECT DISTINCT c.gid, acn.artist_credit
                        FROM cand c JOIN mb_artist_credit_name acn ON acn.artist = c.id)
        SELECT gid, n, min(rec) AS rec FROM (
            SELECT cr.gid::text AS gid, {t_key} AS n, rec.gid::text AS rec
              FROM cred cr JOIN mb_track t ON t.artist_credit = cr.artist_credit
              JOIN mb_recording rec ON rec.id = t.recording
             WHERE {t_key} = ANY(%(f)s)
            UNION ALL
            SELECT cr.gid::text, {r_key}, r.gid::text
              FROM cred cr JOIN mb_recording r ON r.artist_credit = cr.artist_credit
             WHERE {r_key} = ANY(%(f)s)
        ) x GROUP BY gid, n
    """, {"g": gids, "f": forms}):
        out[r["gid"]][r["n"]] = r["rec"]
    return out


def _need(e: Row) -> int:
    """The score a decision needs: min(3, max(1, ⌈10 % of the evidence⌉))."""
    return min(3, max(1, math.ceil(0.1 * (len(e["titles"]) + len(e["albums"])))))


def _scored(e: Row, gids: List[str]) -> Tuple[Dict[str, Dict[str, str]], Dict[str, Set[str]],
                                             Dict[str, int]]:
    """(the matched title keys and their recordings, the album keys, the score)
    per candidate."""
    from canon.match import release_title_keys
    matched = _title_matches(gids, list(e["forms"]))
    albums = release_title_keys(gids) if e["albums"] else {}
    scores = {g: len({e["forms"][n] for n in matched.get(g, ())})
              + len(e["albums"] & albums.get(g, set())) for g in gids}
    return matched, albums, scores


def decide(e: Row, gids: List[str], anchored: Set[str], scored=None) -> Optional[str]:
    """The candidate the evidence names, or None. A candidate needs a score —
    heard titles plus heard albums found in its catalogue — of at least
    min(3, max(1, ⌈10 % of the evidence⌉)), and the top score must be unique:
    a tie is broken only by this node's own anchoring of one of them, then by
    Last.fm's artist MBID; otherwise the name waits."""
    _matched, _albums, scores = scored or _scored(e, gids)
    need = _need(e)
    top = max(scores.values(), default=0)
    if top < need:
        return None
    best = [g for g in gids if scores[g] == top]
    for tie_break in (anchored, e["hints"]):
        narrowed = [g for g in best if g in tie_break]
        if len(best) > 1 and len(narrowed) == 1:
            best = narrowed
    return best[0] if len(best) == 1 else None


def _mb_keys(titles: Iterable[str]) -> Dict[str, str]:
    """title → its compare key (_TITLE_KEY_SQL), for MusicBrainz's own titles."""
    wanted = sorted({t for t in titles if t})
    if not wanted:
        return {}
    return {r["v"]: r["k"] for r in db_query(
        f"SELECT v, {_TITLE_KEY_SQL.format(x='v')} AS k FROM unnest(CAST(%(v)s AS text[])) v",
        {"v": wanted})}


def _confirmed_decision(e: Row, name: str, gid: str, scored,
                        asks) -> Tuple[Optional[bool], Optional[str]]:
    """The slice's decision for `gid` re-made on MusicBrainz's answers: the
    artist is one MusicBrainz knows and calls `name`, the name the candidates
    were drawn by (canon.confirm.phantom_premise), and its
    recordings that matched the heard titles are credited to it under one of
    the heard forms; the heard albums
    count when MusicBrainz's own groups of the artist carry them. Only what the
    decision still lacks is asked — a recording at a time, as many as its need.
    Returns (verdict, the MBID to anchor: a merged one's target); the verdict
    is WAIT while an answer it needs is missing."""
    from canon import confirm
    from discography import release_match_key
    matched, albums, _scores = scored
    need = _need(e)
    a = confirm.artist(gid, asks)
    if a is confirm.WAIT:
        # Asked in the same round: the recordings the decision would need first.
        for _key, rec in sorted(matched.get(gid, {}).items())[:need]:
            asks.need("recording", rec)
        return confirm.WAIT, None
    if not a.known or not confirm.phantom_premise(name, a.data):
        return False, None
    mbids = {gid, a.mbid}
    answered, unanswered = [], []
    for _key, rec in sorted(matched.get(gid, {}).items()):
        ans = mb_answers.answer("recording", rec)
        if ans is None or not ans.fresh:
            unanswered.append(rec)
            continue
        data = mb_answers.recording(ans.target) if ans.known else None
        if data and confirm.credited(data["credit"], mbids):
            answered.append(data["title"])
    keys = _mb_keys(answered)
    heard = {e["forms"][keys[t]] for t in answered if keys.get(t) in e["forms"]}
    album_score = 0
    if e["albums"] & albums.get(gid, set()):
        ans = mb_answers.answer("artist_release_groups", gid)
        if ans is not None and ans.fresh:
            groups = mb_answers.artist_release_groups(ans.target) if ans.known else []
            album_score = len(e["albums"] & {release_match_key(g["title"]) for g in groups})
        elif len(heard) < need:
            asks.lack("artist_release_groups", gid)
    if len(heard) + album_score >= need:
        return True, a.mbid
    for rec in unanswered[:need - len(heard) - album_score]:
        asks.lack("recording", rec)
    return (confirm.WAIT if asks.waiting else False), None


def _anchor(gid: str) -> Optional[str]:
    """The local artist an MB gid belongs to: this node's existing decision,
    else the artist row of MusicBrainz's own name (born canonical) — unless
    that row already stands for another MB entity. Two namesakes on one row
    would pour both discographies onto it; the name waits instead. A node
    without the dump names the row from MusicBrainz's answer, never from a
    slice's row."""
    from canon import confirm
    row = db_query_one("SELECT artist_id::text AS id FROM artist_mbids WHERE mbid = %(g)s::uuid",
                       {"g": gid})
    if row:
        return row["id"]
    if confirm.required():
        name = confirm.mb_name(gid)
        mb = {"name": name} if name else None
    else:
        mb = db_query_one("SELECT name FROM mb_artist WHERE gid = %(g)s::uuid", {"g": gid})
    if not mb:
        return None
    if db_query_one("SELECT 1 AS x FROM artist_mbids WHERE artist_id = %(a)s::uuid",
                    {"a": str(artist_uuid(mb["name"]))}):
        return None
    from canon.identity import _ensure_artist
    from database import get_db_context
    with get_db_context() as db:
        artist_id = str(_ensure_artist(db, mb["name"]))
        db.commit()
    db_execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom') "
               "ON CONFLICT (mbid) DO NOTHING", (gid, artist_id))
    return artist_id


def names_due(limit: int = _RESOLVE_PER_PASS) -> Dict[str, datetime]:
    """The names due a decision of stage B — never tried, new evidence, or new
    MB data (a slice for the name, a dump) since the last try — and covered by
    MB data at all, each with the time it was last touched. Drawn at random:
    what follows a decision (MusicBrainz's answers asked for it, the listens
    it places, the lanes that feed on them) must not go most-scrobbled first.
    One that waits for MusicBrainz's answers is due again when they wake it."""
    return {r["name_key"]: r["touched_at"] for r in db_query(f"""
        SELECT n.name_key, n.touched_at
          FROM pending_scrobble_artists n
         WHERE n.artist_id IS NULL
           AND EXISTS (SELECT 1 FROM pending_scrobbles p WHERE p.name_key = n.name_key)
           AND {_B_DUE_SQL}
           AND ({_MB_SOURCE_COVERS_SQL.format(name='n.name_key')})
           AND NOT {mb_answers.WAITING_SQL.format(subject='scrobble_name', key='n.name_key')}
         ORDER BY random()
         LIMIT %(lim)s""", {"lim": limit})}


@algo_pass()
def resolve_names(limit: int = _RESOLVE_PER_PASS, *, create: bool = True,
                  names: Optional[Dict[str, datetime]] = None) -> Row:
    """Stage B for `names` (names_due when None). With `create` off (the phantom
    layer switched off) only a gid this node already anchors is taken.
    Returns counts, the artists resolved, and whether names are left for
    another pass."""
    from canon import algo_canon, confirm
    stats: Row = {"decided": 0, "resolved": 0, "not_in_mb": 0, "undecided": 0}
    checked = confirm.required()
    touched = names_due(limit) if names is None else names
    due = list(touched)
    resolved: Dict[str, str] = {}
    waiting: Set[str] = set()
    evidence = _evidence(due) if due else {}
    credits = _Credits()
    for nk in due:
        e = evidence.get(nk)
        if e is None or _unplaceable(nk):
            stats["decided"] += 1
            continue
        # The canon lock per name, not per pass: it is also the dump lock
        # the mint and the discography step probe, and held for a whole
        # batch it read to them as a dump reload for tens of seconds.
        with algo_canon() as run:
            if not run:
                break
            run.wrote = False
            stats["decided"] += 1
            read_as, lacking = credits.names(e["credits"].most_common(1)[0][0])
            if lacking:
                mb_answers.enqueue(sorted(lacking), mb_answers.PRIORITY_LISTENING, "scrobble_name", nk)
                waiting.add(nk)
                continue
            gids = _candidates(read_as[-1])
            if not gids:
                stats["not_in_mb"] += 1
                continue
            anchored = {r["gid"] for r in db_query(
                "SELECT mbid::text AS gid FROM artist_mbids WHERE mbid = ANY(%(g)s::uuid[])",
                {"g": gids})}
            if not create:
                gids = [g for g in gids if g in anchored]
            scored = _scored(e, gids) if gids else None
            gid = decide(e, gids, anchored, scored) if gids else None
            if gid and checked:
                asks = mb_answers.Asks("scrobble_name", nk, mb_answers.PRIORITY_LISTENING)
                verdict, gid = _confirmed_decision(e, read_as[-1], gid, scored, asks)
                if verdict is confirm.WAIT:
                    asks.flush()
                    waiting.add(nk)
                    continue
            run.wrote = gid is not None and gid not in anchored
            artist_id = _anchor(gid) if gid else None
        if artist_id is None:
            stats["undecided"] += 1
            continue
        resolved[nk] = artist_id
        stats["resolved"] += 1
    if checked:
        stats["waiting"] = len(waiting)
    due = [nk for nk in due[:stats["decided"]] if nk not in waiting]
    if due:
        # A name touched since it was read — a slice that names one of its
        # artists landed meanwhile — is not stamped: it stays due
        with transaction() as cur:
            _lock_names(cur, due)
            cur.execute("""
                UPDATE pending_scrobble_artists n
                   SET checked_at = CASE WHEN n.touched_at = v.touched_at THEN now()
                                         ELSE n.checked_at END,
                       artist_id = COALESCE((CAST(%(r)s AS jsonb) ->> n.name_key)::uuid, n.artist_id)
                  FROM unnest(CAST(%(n)s AS text[]), CAST(%(t)s AS timestamptz[]))
                       AS v(name_key, touched_at)
                 WHERE n.name_key = v.name_key""",
                        {"n": due, "t": [touched[nk] for nk in due], "r": json.dumps(resolved)})
    stats["artists"] = sorted(set(resolved.values()))
    stats["drain"] = len(due) + len(waiting) >= limit
    return stats


# --------------------------------------------------------------------------
# C — the resolved artists' discographies
# --------------------------------------------------------------------------

# A resolved artist with scrobbles waiting whose shelf stage C can take up now
# (`a`, artists). One whose MusicBrainz facts are not here, or whose answers
# are on their way, is not work left: its slice or its answers wake the pass.
_SHELF_DUE_SQL = f"""(a.last_album_sync IS NULL
    AND EXISTS (SELECT 1 FROM pending_scrobble_artists n JOIN pending_scrobbles p USING (name_key)
                 WHERE n.artist_id = a.id)
    AND EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
    AND NOT {ARTIST_VARIOUS}
    AND ({_MB_SOURCE_COVERS_SQL.format(name='a.name')})
    AND NOT {mb_answers.WAITING_SQL.format(subject='discography', key='a.id::text')})"""


def shelves_answered(artist_ids: Iterable[str]) -> List[str]:
    """Of the artists whose discography's answers have just come, those stage C
    asked them for: the pass that goes on with each is woken, and they are
    returned."""
    mine = [r["id"] for r in db_query(
        f"SELECT a.id::text AS id FROM artists a WHERE a.id = ANY(CAST(%(ids)s AS uuid[])) "
        f"AND {_SHELF_DUE_SQL}", {"ids": list(artist_ids)})]
    if mine:
        wake(artist_ids=mine)
    return mine


def mint_resolved(limit: int = _MINT_PER_PASS) -> Row:
    """Stage C: the discography of every resolved artist with scrobbles waiting
    that was never shelved and can be now (_SHELF_DUE_SQL), drawn at random,
    as stage B draws its names. Outside the canon lock — the mint probes the
    dump lock itself, and would read our hold as a reload."""
    from discography import sync_artist_discography
    stats: Row = {"statuses": Counter(), "artists": []}
    rows = db_query(f"""
        SELECT a.id::text AS id, a.name
          FROM artists a
         WHERE {_SHELF_DUE_SQL}
         ORDER BY random()
         LIMIT %(lim)s""", {"lim": limit})
    stopped = False
    for r in rows:
        status = sync_artist_discography(r["id"], r["name"],
                                         priority=mb_answers.PRIORITY_LISTENING)["status"]
        stats["statuses"][status] += 1
        if status == "success":
            stats["artists"].append(r["id"])
        if status in ("mb_loading", "rate_limited"):
            stopped = True
            break
    # A slice node holds the name the scrobbles carried, not always the
    # canonical one the mint asks about: an artist without a source is
    # canonized and never shelved, so the MB slice stream asks for its name —
    # at the stream's own pace, never on the import's wake (mb_slice_queries.
    # pending_slice_names).
    stats["drain"] = len(rows) >= limit and not stopped
    return stats


# --------------------------------------------------------------------------
# D — through the resolved artist's catalogue
# --------------------------------------------------------------------------

def _catalogue(gids: List[str], forms: List[str], track_hints: List[str],
               recording_hints: List[str] = ()) -> List[Row]:
    """The artist's credited tracks and recordings whose name key is one of
    `forms` (or whose MB track gid Last.fm hinted, or whose recording gid a
    ListenBrainz listen carried — still only the artist's own credits): the
    key, the name it matched by, the recording's own name, its gid and length,
    track gid, and whether the artist heads the credit."""
    t_key, r_key = _TITLE_KEY_SQL.format(x="t.name"), _TITLE_KEY_SQL.format(x="r.name")
    return db_query(f"""
        WITH a AS (SELECT id FROM mb_artist WHERE gid = ANY(%(g)s::uuid[])),
             cred AS (SELECT acn.artist_credit, min(acn.position) AS pos
                        FROM mb_artist_credit_name acn JOIN a ON acn.artist = a.id
                       GROUP BY acn.artist_credit)
        SELECT {t_key} AS n, t.name, rec.name AS recorded, rec.gid::text AS recording, rec.length,
               t.gid::text AS track_gid, cr.pos = 0 AS head
          FROM cred cr JOIN mb_track t ON t.artist_credit = cr.artist_credit
          JOIN mb_recording rec ON rec.id = t.recording
         WHERE {t_key} = ANY(%(f)s) OR t.gid = ANY(CAST(%(h)s AS uuid[]))
            OR rec.gid = ANY(CAST(%(rh)s AS uuid[]))
        UNION
        SELECT {r_key}, r.name, r.name, r.gid::text, r.length, NULL, cr.pos = 0
          FROM cred cr JOIN mb_recording r ON r.artist_credit = cr.artist_credit
         WHERE {r_key} = ANY(%(f)s) OR r.gid = ANY(CAST(%(rh)s AS uuid[]))
    """, {"g": gids, "f": forms, "h": track_hints, "rh": list(recording_hints)})


def _local_tracks(cur, recordings: List[str]) -> Dict[str, List[str]]:
    """recording gid → the local tracks bound to it: a recording binding, an
    owned file's materialized recording, a minted slot."""
    out: Dict[str, List[str]] = defaultdict(list)
    if not recordings:
        return out
    cur.execute("""
        SELECT recording_mbid::text AS rec, track_id::text AS track_id FROM track_mbids
         WHERE recording_mbid = ANY(CAST(%(r)s AS uuid[]))
        UNION
        SELECT recording_mbid::text, track_id::text FROM owned_files
         WHERE recording_mbid = ANY(CAST(%(r)s AS uuid[]))
        UNION
        SELECT recording_mbid::text, track_id::text FROM album_tracks
         WHERE recording_mbid = ANY(CAST(%(r)s AS uuid[]))
    """, {"r": recordings})
    for r in cur.fetchall():
        out[r["rec"]].append(r["track_id"])
    return out


def _named(names: List[Row], artist_name: str) -> List[Row]:
    """The catalogue rows, each with the title a track is born under and the id
    made of it (`own`): a minted slot's rule (occurrence.minted_title), so a
    recording heard as "Song" and as its print "Song (2011 Remaster)" is one
    track, the one a file of either tag is on."""
    from canon.occurrence import minted_title
    out = []
    for n in names:
        title = minted_title(n["name"], n["recorded"])
        out.append(dict(n, title=title, own=str(track_uuid(title, artist_name))))
    return out


def _pointed(row: Row, n: Row) -> bool:
    """The service's MBID for the listen names this catalogue row: Last.fm's
    a track, ListenBrainz's a recording."""
    return ((row["track_mbid"] is not None and n["track_gid"] == row["track_mbid"])
            or (row["recording_mbid"] is not None and n["recording"] == row["recording_mbid"]))


@lru_cache(maxsize=4096)
def _one_song(heard: str, named: str) -> bool:
    """Whether the title of a listen can be a spelling of `named`, the title
    MusicBrainz has for what the listen's MBID names: any form of one a form
    of the other; or both name the same take, mix and numbers and are alike —
    a slip, a word more — or stand in scripts that say nothing of each other.
    Asked only of a row an MBID names: alikeness alone places nothing."""
    from canon.content import _MIX_WORDS
    from streaming.video_title import TAKES, _scripts, words

    def keys(titles: Iterable[str]) -> Set[str]:
        return {k for k in (" ".join(words(t)) for t in titles) if k}

    def apart(ws: Tuple[str, ...]) -> Set[str]:
        return {w for w in ws if w in TAKES or w[0].isdigit() or re.fullmatch(_MIX_WORDS, w)}

    if keys(_title_variants(_FROM.sub("", heard))) & keys(_title_variants(_FROM.sub("", named))):
        return True
    mine, theirs = words(heard), words(named)
    if not mine or not theirs:                      # a title of signs: "!!!"
        return heard.strip() == named.strip()
    if apart(mine) != apart(theirs):
        return False
    if _scripts("".join(mine)).isdisjoint(_scripts("".join(theirs))):
        return True
    return SequenceMatcher(None, " ".join(mine), " ".join(theirs)).ratio() >= _ALIKE


def _ranked(row: Row, forms: List[str], names: List[Row]) -> List[Row]:
    """The catalogue rows that are one scrobble's song, its title keys `forms`:
    the row its MBID names first (_pointed), then the most precise form, the
    artist's own credits before guest spots; last the row its MBID names under
    a title the forms do not know, where it can be the same song's
    (_one_song). An MBID is a hint, never an anchor: a wrong one binds or
    mints no other song."""
    ranked = []
    for n in names:
        if n["n"] in forms:
            rank = -1 if _pointed(row, n) else forms.index(n["n"])
        elif _pointed(row, n) and _one_song(row["title"], n["name"]):
            rank = len(forms)
        else:
            continue
        ranked.append(((rank, not n["head"], n["recording"], n["name"]), n))
    return [n for _key, n in sorted(ranked, key=lambda r: r[0])]


def _timed_first(ranked: List[Row]) -> List[Row]:
    """`ranked`, its recordings a track can be made of first where the one at
    its head is the artist's own but has no length."""
    if ranked and ranked[0]["head"] and not ranked[0]["length"]:
        return sorted(ranked, key=lambda n: not (n["head"] and n["length"]))
    return ranked


def _pick(row: Row, forms: List[str], names: List[Row], local: Dict[str, List[str]],
          lengths: Dict[str, Row]) -> Tuple[Optional[str], Optional[Row]]:
    """(track id, best) for one scrobble with title keys `forms`: the first of
    its recordings (_ranked) this node holds a track for. When nothing here
    carries one, `best` is the catalogue row its own track would be made of
    (None when MB names no recording)."""
    ranked = _ranked(row, forms, names)
    for n in ranked:
        for track_id in local.get(n["recording"], []) + [n["own"]]:
            entry = lengths.get(track_id)
            if entry and _seconds(entry, row["album"]):
                return track_id, None
    return None, next(iter(_timed_first(ranked)), None)


def _answered_recordings(recordings: Iterable[str]) -> Dict[str, Optional[Row]]:
    """recording gid → MusicBrainz's fresh answer for it ({"target", "data",
    "key"} — data None when MusicBrainz does not know it), for those answered
    already: a lookup of its own, or a release lookup that carried it. Asks
    nothing."""
    out: Dict[str, Optional[Row]] = {}
    for ans in mb_answers.fresh_answers("recording", sorted(set(recordings))):
        data = mb_answers.recording(ans.target) if ans.known else None
        out[ans.mbid] = {"target": ans.target, "data": data}
    keys = _mb_keys(v["data"]["title"] for v in out.values() if v["data"])
    for v in out.values():
        v["key"] = keys.get(v["data"]["title"]) if v["data"] else None
    return out


def _pick_confirmed(row: Row, forms: List[str], names: List[Row], local: Dict[str, List[str]],
                    lengths: Dict[str, Row], answers: Dict[str, Row], artist_name: str,
                    mbids: Set[str]) -> Tuple[Optional[str], Optional[Row], Optional[str]]:
    """_pick re-made on MusicBrainz's answers: a recording counts only when
    MusicBrainz credits it to the artist under one of the scrobble's forms, or,
    where the scrobble's MBID names it, under a title that can be the same
    song's; a local track bound to it counts only when it is MusicBrainz's recording by
    title and length (a binding a peer or a slice wrote names no more than
    that), and its own track is named by MusicBrainz's title. What decides is
    asked first and nothing after it: the recordings a track here carries,
    then the others until one can be the song's own track — a live band's
    song has hundreds. Returns (track id, the answer a recording track would
    be minted from, the recording to ask about first — the scrobble then
    waits for it)."""
    from canon import confirm

    def here(track_ids: List[str]) -> List[str]:
        return [t for t in track_ids
                if lengths.get(t) and _seconds(lengths[t], row["album"])]

    def confirmed(n: Row, info: Row) -> Optional[Row]:
        data = info["data"]
        return data if (data and (info["key"] in forms
                                  or _pointed(row, n) and _one_song(row["title"], data["title"]))
                        and confirm.credited(data["credit"], mbids)) else None

    def track_of(n: Row, info: Row, data: Row) -> Optional[str]:
        own = str(track_uuid(data["title"], artist_name))
        return next((t for t in here(local.get(n["recording"], []) + local.get(info["target"], [])
                                     + [own])
                     if t == own or confirm.recording_premise(t, data, mbids)), None)

    ranked = _ranked(row, forms, names)
    for n in ranked:
        if not here(local.get(n["recording"], []) + [n["own"]]):
            continue
        info = answers.get(n["recording"])
        if info is None:
            return None, None, n["recording"]
        data = confirmed(n, info)
        track_id = data and track_of(n, info, data)
        if track_id:
            return track_id, None, None
    untimed = None
    for n in _timed_first(ranked):
        if untimed and not (n["head"] and n["length"]):
            break
        info = answers.get(n["recording"])
        if info is None:
            return None, None, n["recording"]
        data = confirmed(n, info)
        if data is None:
            continue
        track_id = track_of(n, info, data)
        if track_id:
            return track_id, None, None
        if data["length_ms"] or not confirm.heads(data["credit"], mbids):
            return None, data, None
        untimed = untimed or data
    return None, untimed, None


def _mint_recording_tracks(cur, tracks: Dict[str, str], artist_id: str) -> int:
    """The canonical tracks of listened recordings no album here carries
    (track id → MB's name), primary to the resolved artist; returns how many
    are new. Born canonical like a slot: the id is track_uuid of MB's name
    and artist, so a later rip or mint of the same song lands on it."""
    from transliterate import latinize
    new = execute_values(cur, "INSERT INTO tracks (id, title, title_latin) VALUES %s "
                              "ON CONFLICT (id) DO NOTHING RETURNING 1",
                         [(t, name[:500], latinize(name[:500])) for t, name in tracks.items()],
                         fetch=True)
    execute_values(cur, "INSERT INTO track_artists (track_id, role, artist_id) VALUES %s "
                        "ON CONFLICT DO NOTHING",
                   [(t, "primary", artist_id) for t in tracks])
    return len(new)


def bind_catalogue(extra_artists: Iterable[str] = ()) -> Row:
    """Stage D for the resolved names due a placement attempt — never tried
    since resolution, new scrobbles, or a mint of their artist since — plus
    the artists in `extra_artists`. Stamps each name's attempt; `newest` is
    the latest start among the listens written.

    A recording MB names that no track here carries — a single, a
    compilation or live record, a bonus track, an album never fully timed —
    gets its own canonical track when the artist heads its credit and MB
    knows its length: the listen is placed on the song, the album it came
    from is never minted for it (the discography keeps to studio albums and
    EPs). A guest spot, or a recording without a length, waits."""
    from canon import confirm
    stats: Row = {"bound": 0, "tracks_minted": 0, "not_in_catalogue": 0, "not_minted": 0,
                  "newest": None}
    checked = confirm.required()
    if checked:
        stats["waiting"] = 0
    # A name whose scrobbles wait for MusicBrainz's answers is due again when
    # they wake it.
    artists = db_query(f"""
        SELECT n.artist_id::text AS artist_id, a.name, array_agg(DISTINCT n.name_key) AS names,
               (SELECT array_agg(am.mbid::text) FROM artist_mbids am
                 WHERE am.artist_id = n.artist_id) AS gids
          FROM pending_scrobble_artists n
          JOIN artists a ON a.id = n.artist_id
         WHERE EXISTS (SELECT 1 FROM pending_scrobbles p WHERE p.name_key = n.name_key)
           AND ({_D_DUE_SQL} OR n.artist_id = ANY(CAST(%(x)s AS uuid[])))
           AND NOT {mb_answers.WAITING_SQL.format(subject='scrobble_name', key='n.name_key')}
         GROUP BY n.artist_id, a.name""", {"x": sorted(set(extra_artists))})
    for art in artists:
        if not art["gids"]:
            continue
        mbids = set(art["gids"])
        if checked:
            for gid in art["gids"]:
                ans = mb_answers.answer("artist", gid)
                if ans is not None and ans.known:
                    mbids.add(ans.target)
        asks: Dict[str, mb_answers.Asks] = {}
        for cur, rows in _chunks(art["names"]):
            keys = _title_keys(r["title"] for r in rows)
            forms = sorted({f for ks in keys.values() for f in ks})
            hints = sorted({r["track_mbid"] for r in rows if r["track_mbid"]})
            recs = sorted({r["recording_mbid"] for r in rows if r["recording_mbid"]})
            names = _named(_catalogue(art["gids"], forms, hints, recs), art["name"])
            local = _local_tracks(cur, sorted({n["recording"] for n in names}))
            own = [n["own"] for n in names]
            if checked:
                answers = _answered_recordings(n["recording"] for n in names)
                own += [str(track_uuid(v["data"]["title"], art["name"]))
                        for v in answers.values() if v["data"]]
                local.update(_local_tracks(cur, sorted({v["target"] for v in answers.values()
                                                        if v["target"]})))
            lengths = _track_lengths(cur, [t for ts in local.values() for t in ts] + own)
            binds, recording_tracks = [], {}
            for r in rows:
                if checked:
                    track_id, mb, ask = _pick_confirmed(r, keys[r["title"]], names, local, lengths,
                                                        answers, art["name"], mbids)
                    if ask:
                        asks.setdefault(r["name_key"], mb_answers.Asks(
                            "scrobble_name", r["name_key"], mb_answers.PRIORITY_LISTENING)
                        ).lack("recording", ask)
                        stats["waiting"] += 1
                    elif track_id:
                        entry = lengths[track_id]
                        binds.append({**r, "track_id": track_id,
                                      "seconds": _seconds(entry, r["album"]),
                                      "media_file_id": entry["media_file_id"]})
                    elif mb and confirm.heads(mb["credit"], mbids) and mb["length_ms"]:
                        # The recording's own track, born under MusicBrainz's title.
                        track_id = str(track_uuid(mb["title"], art["name"]))
                        recording_tracks[track_id] = mb["title"]
                        binds.append({**r, "track_id": track_id, "seconds": mb["length_ms"] / 1000,
                                      "media_file_id": None})
                    else:
                        stats["not_minted" if mb else "not_in_catalogue"] += 1
                    continue
                track_id, best = _pick(r, keys[r["title"]], names, local, lengths)
                if track_id:
                    entry = lengths[track_id]
                    binds.append({**r, "track_id": track_id,
                                  "seconds": _seconds(entry, r["album"]),
                                  "media_file_id": entry["media_file_id"]})
                elif best and best["head"] and best["length"]:
                    track_id = best["own"]
                    recording_tracks[track_id] = best["title"]
                    binds.append({**r, "track_id": track_id, "seconds": best["length"] / 1000,
                                  "media_file_id": None})
                else:
                    stats["not_minted" if best else "not_in_catalogue"] += 1
            if recording_tracks:
                stats["tracks_minted"] += _mint_recording_tracks(cur, recording_tracks,
                                                                 art["artist_id"])
            written = _commit_binds(cur, binds)
            stats["bound"] += len(written)
            stats["newest"] = max([t for t in (*written, stats["newest"]) if t], default=None)
        for a in asks.values():
            a.flush()
        # A name that now waits has its attempt unstamped (as an artist's
        # watermark is, canon.confirm.unstamp): when its answers wake it, the
        # pass takes it again — its artist is no longer one the pass names.
        with transaction() as cur:
            _lock_names(cur, art["names"])
            cur.execute("UPDATE pending_scrobble_artists "
                        "SET checked_at = CASE WHEN name_key = ANY(%s) THEN NULL ELSE now() END "
                        "WHERE name_key = ANY(%s)", (sorted(asks), art["names"]))
    return stats


def waiting_breakdown(source: Optional[str] = None) -> Row:
    """The waiting scrobbles by what comes next: `queue` — the resolver will
    still try (a name not decided since its last change or with MB data to
    come, an artist whose discography is not minted, a placement not tried
    since the last change); `no_artist` — decided: MusicBrainz cannot place
    the artist; `no_title` — tried: the artist's catalogue holds no match
    (MB does not know the title, never timed the recording, or the artist
    only guests on it). Decided per name, weighted by its scrobbles — of
    `source` alone, or of every import."""
    covered = _MB_SOURCE_COVERS_SQL.format(name="n.name_key")
    # COALESCE: a node without a dump reads NULL from the dump-marker arm,
    # and a name must land in exactly one count.
    b_due, d_due = f"COALESCE({_B_DUE_SQL}, FALSE)", f"COALESCE({_D_DUE_SQL}, FALSE)"
    return db_query_one(f"""
        WITH w AS (SELECT name_key, count(*) AS c FROM pending_scrobbles
                    WHERE %(s)s::listen_source IS NULL OR source = %(s)s::listen_source
                    GROUP BY name_key)
        SELECT COALESCE(sum(w.c) FILTER (
                   WHERE n.artist_id IS NULL AND (NOT ({covered}) OR {b_due})
                      OR n.artist_id IS NOT NULL AND (a.last_album_sync IS NULL OR {d_due})), 0)::int
                   AS queue,
               COALESCE(sum(w.c) FILTER (
                   WHERE n.artist_id IS NULL AND ({covered}) AND NOT {b_due}), 0)::int AS no_artist,
               COALESCE(sum(w.c) FILTER (
                   WHERE n.artist_id IS NOT NULL AND a.last_album_sync IS NOT NULL
                     AND NOT {d_due}), 0)::int AS no_title
          FROM w JOIN pending_scrobble_artists n USING (name_key)
          LEFT JOIN artists a ON a.id = n.artist_id""", {"s": source})


# --------------------------------------------------------------------------
# The pass, and the consumer that runs it
# --------------------------------------------------------------------------

_wake_event = threading.Event()
_scope_lock = threading.Lock()
# A pass, or the start of an import session's reading: never both at once.
_pass_lock = threading.Lock()
_scope: Row = {"full": False, "names": set(), "artists": set()}
_started = False


def wake(names: Optional[Iterable[str]] = None, artist_ids: Optional[Iterable[str]] = None) -> None:
    """Ask for a pass (any thread). With no scope, stage A covers every waiting
    scrobble — something happened that can bring any track (a scan, a sync,
    the phantom layer switched on); a scoped wake names what just changed:
    names that got scrobbles, artists a mint just shelved — or nothing
    (`names=()`): a slice or a dump makes its names due by itself (names_due)."""
    _keep_scope({"full": names is None and artist_ids is None, "names": names or (),
                 "artists": [str(a) for a in (artist_ids or ())]})
    _wake_event.set()


def _keep_scope(scope: Row) -> None:
    """`scope` is the next pass's too — a wake's, or a failed pass's own."""
    with _scope_lock:
        _scope["full"] = _scope["full"] or scope["full"]
        _scope["names"].update(scope["names"])
        _scope["artists"].update(scope["artists"])


def start() -> None:
    """Start the consumer (backend startup); a waiting room the last run left
    is worked through at once."""
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_consume, daemon=True, name="scrobble-canon").start()
    if db_query_one("SELECT 1 AS x FROM pending_scrobbles LIMIT 1"):
        wake()


def _take_scope() -> Optional[Row]:
    """The scope the next pass takes — None while an import session reads
    (lastfm_history.reading, listenbrainz_history.reading), the scope kept
    for the pass the session's end wakes. The session reads the newest scrobbles
    first: a pass meanwhile would grow the engaged set — and what feeds on
    it, the similar artists and both slice streams — in the order the owner
    listened. Taken under _pass_lock, which a session waits on before it reads
    (wait_for_pass): a pass and a session's reading never overlap."""
    import lastfm_history
    import listenbrainz_history
    if lastfm_history.reading() or listenbrainz_history.reading():
        return None
    with _scope_lock:
        scope = {"full": _scope["full"], "names": sorted(_scope["names"]),
                 "artists": sorted(_scope["artists"])}
        _scope.update(full=False, names=set(), artists=set())
    return scope


def wait_for_pass() -> None:
    """Return once no pass runs — for an import session about to read, which
    has made its reading() true already, so none starts after."""
    with _pass_lock:
        pass


def _consume() -> None:
    from desktop.p2p import load_meter
    while True:
        _wake_event.wait()
        # Held while HQPlayer plays here — before the pass lock, which an
        # import session waits on (wait_for_pass), so never inside a pass;
        # the wakes that come meanwhile are this pass's (LISTEN-YIELD-1)
        load_meter.listening.hold()
        _wake_event.clear()
        with _pass_lock:
            scope = _take_scope()
            if scope is None:
                continue
            try:
                drain = run_pass(scope)
            except Exception as e:
                logger.error("scrobble canon pass failed: %s", e, exc_info=True)
                _keep_scope(scope)
                continue
        if drain:
            wake(names=())


def run_pass(scope: Row) -> bool:
    """One pass: A over the scope and the names due a decision — what made one
    due, a slice or a dump, may be what its credit is read by — then B, C and
    D where MusicBrainz data allows, then what the new listens wake. Returns
    whether a stage hit its cap with work left (the consumer runs another
    pass)."""
    import mb_backend
    from discography import _mb_load_in_progress
    from routers.settings import _read as read_setting
    loading = _mb_load_in_progress()
    placing = mb_backend.LOCAL_DUMP and not loading
    due = names_due() if placing else {}
    known = bind_known(None if scope["full"] else sorted({*scope["names"], *due}), loading)
    stats: Row = {"echoes": drop_echoes(), "bound_known": len(known)}
    newest = max(known, default=None)
    minted = False
    drain = False
    if placing:
        create = bool(read_setting("discovery.phantom_layer"))
        resolve = resolve_names(create=create, names=due)
        mint = mint_resolved() if create else {"statuses": Counter(), "artists": [], "drain": False}
        catalogue = bind_catalogue(set(scope["artists"]) | set(resolve["artists"])
                                   | set(mint["artists"]))
        drain = resolve["drain"] or mint["drain"]
        stats.update(resolved=resolve.get("resolved", 0), minted=len(mint["artists"]),
                     mint=dict(mint["statuses"]), catalogue=catalogue)
        newest = max([t for t in (newest, catalogue["newest"]) if t], default=None)
        minted = bool(mint["artists"])
    if newest is not None:
        _after_binding(minted=minted, newest=newest)
    with transaction() as cur:
        _drop_empty_names(cur)
    import lastfm_history
    lastfm_history.resume_below_budget()
    logger.info("scrobble canon pass: %s", stats)
    return drain


def _after_binding(minted: bool, newest) -> None:
    """Listens landed (the latest of them began at `newest`): the
    Listening-history cards follow them, and the engaged set grew. Wake what
    feeds on it here — the background loop (the Last.fm top set, which the
    import's artists enter only by their last 90 days, LASTFM-LAZY-1), the DB steps
    (credit heads, shelves), the notary for the new canonical tracks — and the
    screens. The network lanes are not woken: the walk (analysis for the new
    canonical tracks) and both slice cycles take what the import brought at
    their own pace, mixed with everything else they ask about, so no request
    follows an import as its echo."""
    import background_enrichment
    from playback.sessions import rebuild_imported_sessions
    from routers.settings import notify_library_subscribers
    with transaction(RealDictCursor) as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
        rebuild_imported_sessions(cur, touched=newest)
    background_enrichment.wake("history import")
    background_enrichment.wake_db_steps("history import")
    notify_library_subscribers()
    if minted:
        import notary
        notary.wake("scrobble canon")


# --------------------------------------------------------------------------
# Measuring before trusting: read-only report and evaluation
# --------------------------------------------------------------------------

def evaluate(limit: int = 300, titles: Optional[int] = None) -> Row:
    """Stage B's decision against answers already known: owned artists whose
    MBID the owned canon verified by content. Each plays a scrobbled name —
    its owned titles and albums as the evidence, no local anchoring to lean
    on — and the decision is compared with the verified gid. `titles` keeps
    only that many titles and no albums: the long tail's sparse evidence.
    Read-only."""
    stats: Row = Counter()
    wrong: List[str] = []
    credits = _Credits()
    for a in db_query("""
        SELECT a.id::text AS id, a.name, array_agg(am.mbid::text) AS gids
          FROM artists a JOIN artist_mbids am ON am.artist_id = a.id
         WHERE am.confidence = 'overlap_verified'
         GROUP BY a.id, a.name
         ORDER BY md5(a.id::text)
         LIMIT %(lim)s""", {"lim": limit}):
        rows = [{"name_key": "x", "artist": a["name"], "title": r["title"], "album": r["album"],
                 "artist_mbid": None} for r in db_query("""
            SELECT DISTINCT t.title, al.title AS album
              FROM track_artists ta
              JOIN tracks t ON t.id = ta.track_id
              JOIN owned_files mf ON mf.track_id = t.id
              JOIN album_variants av ON av.id = mf.album_variant_id
              JOIN albums al ON al.id = av.album_id
             WHERE ta.artist_id = %(a)s::uuid AND ta.role = 'primary'""", {"a": a["id"]})]
        if not rows:
            continue
        if titles is not None:
            rows = [dict(r, album=None) for r in
                    sorted(rows, key=lambda r: hashlib.md5(r["title"].encode()).hexdigest())[:titles]]
        e = _evidence_of(rows)["x"]
        gids = _candidates(credits.names(a["name"])[0][-1])
        gid = decide(e, gids, set()) if gids else None
        if gid is None:
            stats["undecided"] += 1
        elif gid in a["gids"]:
            stats["correct"] += 1
        else:
            stats["wrong"] += 1
            wrong.append(f"{a['name']} → {gid}")
    decided = stats["correct"] + stats["wrong"]
    stats["precision"] = round(stats["correct"] / decided, 4) if decided else None
    return {**stats, "wrong_examples": wrong[:15]}


def gap_report() -> Row:
    """Where the waiting scrobbles of resolved artists stand, read from this
    node — nothing is written. `placeable_now`: stage D places it on its
    next try on a track this node holds. `track_from_<kind>`: it will get a
    track of its own, and <kind> says why no album here carries it — the
    album the discography mint makes (an Album or EP with no disqualifying
    secondary type) is here but its picked edition lacks the recording
    (`edition_lacks_track`, a bonus track) or was never minted
    (`album_not_minted`, no fully timed release), else the release groups
    that do carry it are `single`, `compilation`, `live` or `other` (or it
    is on no release: `no_release`).
    `wait_no_recording`: the title names no recording of the artist;
    `wait_guest_spot`: the artist does not head the credit; `wait_no_length`:
    MB has no length for it."""
    from desktop.p2p.mb_slice_queries import SHELF_NOT_SECONDARY, SHELF_PRIMARY
    scrobbles: Counter = Counter()
    groups: Dict[str, Set[str]] = defaultdict(set)
    other_kinds: Counter = Counter()
    here = {r["rg"] for r in db_query(
        "SELECT musicbrainz_id::text AS rg FROM albums WHERE musicbrainz_id IS NOT NULL")}
    artists = db_query("""
        SELECT a.name, array_agg(DISTINCT n.name_key) AS names,
               (SELECT array_agg(am.mbid::text) FROM artist_mbids am
                 WHERE am.artist_id = n.artist_id) AS gids
          FROM pending_scrobble_artists n JOIN artists a ON a.id = n.artist_id
         WHERE EXISTS (SELECT 1 FROM pending_scrobbles p WHERE p.name_key = n.name_key)
         GROUP BY n.artist_id, a.name""")
    for art in artists:
        if not art["gids"]:
            continue
        for cur, rows in _chunks(art["names"], locked=False):
            keys = _title_keys(r["title"] for r in rows)
            forms = sorted({f for ks in keys.values() for f in ks})
            hints = sorted({r["track_mbid"] for r in rows if r["track_mbid"]})
            names = _named(_catalogue(art["gids"], forms, hints), art["name"])
            local = _local_tracks(cur, sorted({n["recording"] for n in names}))
            lengths = _track_lengths(cur, [t for ts in local.values() for t in ts]
                                     + [n["own"] for n in names])
            t_key, r_key = _TITLE_KEY_SQL.format(x="t.name"), _TITLE_KEY_SQL.format(x="r.name")
            carriers = db_query(f"""
                WITH a AS (SELECT id FROM mb_artist WHERE gid = ANY(%(g)s::uuid[])),
                     cred AS (SELECT DISTINCT acn.artist_credit FROM mb_artist_credit_name acn
                                JOIN a ON acn.artist = a.id),
                     hit AS (SELECT {t_key} AS n, t.gid AS track_gid, t.recording
                               FROM cred JOIN mb_track t ON t.artist_credit = cred.artist_credit
                              WHERE {t_key} = ANY(%(f)s) OR t.gid = ANY(CAST(%(h)s AS uuid[]))
                             UNION
                             SELECT {r_key}, NULL, r.id
                               FROM cred JOIN mb_recording r ON r.artist_credit = cred.artist_credit
                              WHERE {r_key} = ANY(%(f)s))
                SELECT DISTINCT hit.n, hit.track_gid::text AS track_gid, rg.gid::text AS rg,
                       pt.name AS primary_type,
                       ARRAY(SELECT st.name FROM mb_release_group_secondary_type_join j
                               JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type
                              WHERE j.release_group = rg.id) AS secondary
                  FROM hit
                  JOIN mb_track t2 ON t2.recording = hit.recording
                  JOIN mb_medium m ON m.id = t2.medium
                  JOIN mb_release r ON r.id = m.release
                  JOIN mb_release_group rg ON rg.id = r.release_group
                  LEFT JOIN mb_release_group_primary_type pt ON pt.id = rg.type
            """, {"g": art["gids"], "f": forms, "h": hints})
            for r in rows:
                track_id, best = _pick(r, keys[r["title"]], names, local, lengths)
                if track_id:
                    scrobbles["placeable_now"] += 1
                    continue
                if best is None or not best["head"] or not best["length"]:
                    scrobbles["wait_no_recording" if best is None else
                              "wait_guest_spot" if not best["head"] else "wait_no_length"] += 1
                    continue
                forms_of = set(keys[r["title"]])
                mine = [c for c in carriers
                        if c["n"] in forms_of or (r["track_mbid"] and c["track_gid"] == r["track_mbid"]
                                                  and _one_song(r["title"], c["n"]))]
                shelf = [c for c in mine if c["primary_type"] in SHELF_PRIMARY
                         and not set(c["secondary"]) & SHELF_NOT_SECONDARY]
                if shelf:
                    kind = ("edition_lacks_track" if any(c["rg"] in here for c in shelf)
                            else "album_not_minted")
                    carriers_of = shelf
                else:
                    secondary = {s for c in mine for s in c["secondary"]}
                    kind = ("no_release" if not mine
                            else "single" if any(c["primary_type"] == "Single" for c in mine)
                            else "compilation" if "Compilation" in secondary
                            else "live" if "Live" in secondary else "other")
                    carriers_of = mine
                    if kind == "other":
                        other_kinds[" + ".join(sorted({c["primary_type"] or "?" for c in mine}
                                                      | secondary))] += 1
                scrobbles[f"track_from_{kind}"] += 1
                groups[kind].update(c["rg"] for c in carriers_of)
    return {"scrobbles": dict(scrobbles), "release_groups": {k: len(v) for k, v in groups.items()},
            "other_kinds": dict(other_kinds.most_common(12))}


if __name__ == "__main__":
    import argparse
    import pprint
    parser = argparse.ArgumentParser(description="Imported-scrobble canon: read-only checks")
    parser.add_argument("--eval", action="store_true", help="stage B against verified owned artists")
    parser.add_argument("--gap", action="store_true", help="why resolved names' scrobbles still wait")
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument("--titles", type=int, default=None, help="eval: sparse evidence")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if args.eval:
        pprint.pprint(evaluate(args.limit, args.titles))
    if args.gap:
        pprint.pprint(gap_report())
