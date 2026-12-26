"""
MusicBrainz-scope Discovery: search the local MB dump and mint a chosen
artist into phantom entities.

The dump (optional, ~26 GB) holds the whole catalog — 3.0M artists, 4.7M
release groups — so a user can search BEYOND their library and stream what
they find (the built-in YouTube provider needs a title + duration, which
only materialized phantom entities carry; a lossless provider is not
in the distribution). Flow: search → click → the artist's whole slice runs
through the UNCHANGED canon pipeline (discography.sync_artist_discography:
phantom albums + tracklists with durations + genres + CAA covers) → the
user lands on the entity they clicked and streams it.

Search reuses the canon-era trigram/lower indexes on mb_artist /
mb_artist_alias / mb_release_group — fuzzy matching costs nothing extra
(typo "radiohed" finds Radiohead; the alias arm finds "On a Friday").
mb_recording (41M) is deliberately NOT searched: no name index, and the
import unit is the artist slice anyway — the UI scope says "Artist or
album".

Release groups are pre-filtered to what the canon pipeline will actually
materialize (SHELF_PRIMARY minus SHELF_NOT_SECONDARY) so search
never shows a click-dead compilation/live row it would then refuse to mint.

P2P search for dump-less nodes was originally DEFERRED over dump-node load
and download-incentive concerns; REVERSED 2026-08-10 (Valerii) with the
load shaped out of it: artist-name-only, indexed-only matching on the serve
path (no trigram — mb_slice_queries.search_artists), requester-side node
ROTATION (spreads load, adds failover, and no single dump node sees the
full search stream) and a per-node COOLDOWN so unlimited search remains a
reason to download the dump. Click-to-mint fetches the artist's slice via
the existing signed slice protocol, after which the unchanged canon/mint
pipeline runs — remote is a thin acquisition layer, not a parallel one.
"""

import logging
import re
import threading
import time
import unicodedata
from typing import Optional

import mb_answers
from db_pool import db_execute, db_query, db_query_one
from sql_queries import mb_latin_name
from uuid_utils import normalize

logger = logging.getLogger(__name__)

# Requester-side politeness for remote search, shaped for the human
# "type → look → refine" pattern: a BURST of requests per node is free, the
# SUSTAINED rate matches the old fixed 10s interval. A fixed interval was
# wrong here — with a single reachable dump node (the common early-network
# topology) the second refinement inside 10s hit the cooldown wall. A
# script still feels the wall immediately: burst exhausts in seconds and
# refills at one request per 10s.
REMOTE_BURST = 3
REMOTE_BURST_WINDOW_S = 30.0
_remote_lock = threading.Lock()
_remote_hits: dict = {}          # url -> [monotonic ts of recent requests]
_remote_rr = 0                   # round-robin cursor
# Each source is read through the pinned peer client, as every peer read is,
# one client a source kept between searches: its /health — the channel
# checked against the key the source was found under, and the key a signed
# request names — is asked once, and a search is then one exchange (urllib
# makes a TLS handshake a request; the httpx pool this replaced spared it, a
# measured ~0.2 s). A search on a source, its first /health included, has
# the five seconds the read had: a live source slow to say its /health (its
# counts read again on a busy node) is still a source. An address that
# answers nothing costs the connect's second and a half, as before — counted
# against its burst — and its client is dropped, so the next search asks its
# /health again. A search beside one in flight on
# the same source takes a client of its own rather than wait behind it (a
# client is one exchange at a time: it keeps the last one's status and
# deadline).
REMOTE_SEARCH_S = 5.0
REMOTE_CONNECT_S = 1.5
_remote_clients: dict = {}       # (url, node key, signer's key) -> (client, its lock)

SOURCES_KEY = "mb.search_sources"


def _listed_sources() -> Optional[list]:
    """The slice cycle's last map (desktop/p2p/mb_slice_cycle.py), None
    before its first probe. A source is an address and the node key its
    channel was pinned to there. A map whose entries carry no key was written
    by a release before 2026-12-05: it is read as no map yet, until the
    cycle's next probe — which a search asks for — writes it again."""
    row = db_query_one(
        "SELECT value FROM user_settings WHERE key = %(k)s", {"k": SOURCES_KEY})
    if row is None:
        return None
    entries = row.get("value") or []
    keyed = [s for s in entries if s.get("url") and s.get("node")]
    return None if entries and not keyed else keyed


def _ask_for_sources() -> None:
    """Ask the launcher's P2P layer (or this backend's cycle) to probe the
    sources again; it persists the fresh map and NOTIFYs sautium_mb_sources,
    which pushes an {"t": "mb"} event to open tabs and moves the chip."""
    try:
        db_execute("NOTIFY sautium_mb_sources_request")
    except Exception as e:
        logger.warning(f"mb sources re-probe not asked: {e}")


def remote_sources(kind: Optional[str] = None) -> list:
    """Peer slice/search sources the MB slice cycle persists on every probe
    (manual + LAN + DHT "mbdump" capability walk), each {url, kind, node}.
    The backend's request-time consumers only read that map. Stale entries
    cost one failed probe and a rotation step. kind: "dump" (full dump, can
    search) or "replica" (blobs only, slice re-serve)."""
    sources = _listed_sources() or []
    if kind:
        sources = [s for s in sources if s.get("kind") == kind]
    return sources


def _sharing() -> bool:
    """The "P2P sharing" switch: a node that does not give does not take —
    off, no search, mint or resolve asks another node anything."""
    from routers.sync import sharing_enabled
    return sharing_enabled()


def remote_available() -> bool:
    return _sharing() and bool(remote_sources("dump"))


def state() -> dict:
    """Live MB-scope capability for the UI chip: 'local' (full dump),
    'remote' (dump peers known), 'searching' (P2P is up but no source
    probe round has completed yet — the key is absent), 'off' (P2P sharing
    is off: the network is not asked), 'none' (probed and found nothing).
    Rides /api/events as {"t": "mb"} so the chip updates without a page
    reload."""
    if available():
        return {"available": True, "remote": False, "state": "local"}
    if not _sharing():
        return {"available": False, "remote": False, "state": "off"}
    listed = _listed_sources()
    if listed is not None:
        if any(s.get("kind") == "dump" for s in listed):
            return {"available": True, "remote": True, "state": "remote"}
        return {"available": False, "remote": False, "state": "none"}
    return {"available": False, "remote": False, "state": "searching"}


def remote_search(q: str, limit: int = 10) -> dict:
    """Search artist candidates on remote dump nodes, rotating across them.

    Returns {"status": "ok", "artists": [...], "node": url} |
    {"status": "no_peers"} | {"status": "cooldown", "retry_in": seconds} |
    {"status": "sharing_off"} | {"status": "too_short"}: nobody is asked what
    a dump node refuses (mb_slice_queries.searchable), and one character of
    Han or kana is refused by the nodes up to 0.3.22 alone. Rotation +
    failover: start at the round-robin cursor, skip nodes whose burst is
    exhausted, take the first that answers; 429, such a refusal or a
    transport error moves to the next node. An empty list is the word of one
    node, whose catalogue may be older or partial, so another is asked before
    it is given (SEARCH-WORDS-1): in what is left of the empty one's own
    REMOTE_SEARCH_S, so nobody waits longer than for one slow node, and not
    where that is too short to reach one. A name no node has costs two nodes a
    search each. Failed attempts count as spend — a dead node must not be free
    to hammer. Each read is the pinned peer client's, signed when this node
    has an identity (B-147, B-257). The order is the answering node's: up to
    0.3.22 it says nothing of who is likely."""
    global _remote_rr
    if not _sharing():
        return {"status": "sharing_off"}
    from desktop.p2p.mb_slice_queries import searchable
    if not searchable(q):
        return {"status": "too_short"}
    listed = _listed_sources()
    keys = {s["url"]: s["node"] for s in listed or [] if s.get("kind") == "dump"}
    dumps = list(keys)
    if not dumps:
        if listed is None:
            _ask_for_sources()
        return {"status": "no_peers"}

    now = time.monotonic()
    with _remote_lock:
        order = [dumps[(_remote_rr + i) % len(dumps)] for i in range(len(dumps))]
        _remote_rr = (_remote_rr + 1) % len(dumps)
        ready = []
        for u in order:
            stamps = [t for t in _remote_hits.get(u, [])
                      if now - t < REMOTE_BURST_WINDOW_S]
            _remote_hits[u] = stamps
            if len(stamps) < REMOTE_BURST:
                ready.append(u)
        if not ready:
            soonest = min(REMOTE_BURST_WINDOW_S - (now - min(_remote_hits[u]))
                          for u in order if _remote_hits.get(u))
            return {"status": "cooldown", "retry_in": round(max(soonest, 1.0))}

    from desktop.api_client import BackendAPIClient
    from config import settings as app_settings
    from p2p_identity import peer_identity
    identity = peer_identity(app_settings)
    signer = identity.pubkey if identity is not None else None
    with _remote_lock:
        current = {(u, keys[u], signer) for u in dumps}
        for gone in [k for k in _remote_clients if k not in current]:
            del _remote_clients[gone]
    none_found = None           # the answer of a node that found nothing
    until = None                # and the time its search had, for the next one's
    too_short = False
    for url in ready:
        deadline = until or time.monotonic() + REMOTE_SEARCH_S
        if until and until - time.monotonic() < REMOTE_CONNECT_S:
            break
        source = (url, keys[url], signer)
        with _remote_lock:
            _remote_hits.setdefault(url, []).append(time.monotonic())
            if source not in _remote_clients:
                _remote_clients[source] = (
                    BackendAPIClient(url, peer=identity, remote=True, expected_pubkey=keys[url]),
                    threading.Lock())
            api, in_use = _remote_clients[source]
        kept = in_use.acquire(blocking=False)
        if not kept:
            api = BackendAPIClient(url, peer=identity, remote=True, expected_pubkey=keys[url])
        api.connect_timeout = REMOTE_CONNECT_S
        try:
            found = None
            api.session_deadline = deadline
            if api.peer_pubkey is None:
                api.get_health()
            if api.peer_pubkey is not None:
                found = api.mb_search(q)
            refused, seen = api.last_http_error, api.seen_pubkey
        finally:
            if kept:
                in_use.release()
        if isinstance(found, dict) and isinstance(found.get("artists"), list):
            answer = {"status": "ok", "artists": found["artists"][:limit], "node": url}
            if answer["artists"] or none_found:
                return answer
            none_found, until = answer, deadline
            continue
        if refused == 429:
            continue
        if refused in (400, 422) and len(q) == 1:
            too_short = True
            continue
        if kept:
            with _remote_lock:
                _remote_clients.pop(source, None)
        if seen is not None and seen != keys[url]:
            why = f"another node answers there ({seen[:16]}…, listed {keys[url][:16]}…)"
        else:
            why = f"HTTP {refused}" if refused else "no answer"
        logger.info(f"MB remote search via {url} failed: {why}")
    if none_found:
        return none_found
    if too_short:
        return {"status": "too_short"}
    # Every known source failed — the "dump node disappeared" moment: the
    # fresh map is likely [], and the chip goes to disabled.
    _ask_for_sources()
    return {"status": "no_peers"}

from caa import CAA_FRONT_URL as _CAA_FRONT_URL

# A click on a node without the dump waits this long for MusicBrainz to
# answer for the artist (the person's ask goes first in the queue, one a
# second); past it the person is told to try again shortly.
_CONFIRM_WAIT_S = 15.0
_CONFIRM_RETRY_S = 30

# Every name that begins with the typed text ranks alike, thousands of them for
# a short one: the one meant is the one with the most records, so the records
# are counted before the list is cut, never after.
_ARTIST_SQL = f"""
WITH cand AS (
    SELECT a.id, a.gid::text AS gid, a.name, a.comment,
           GREATEST(similarity(lower(a.name), lower(%(q)s)),
                    CASE WHEN lower(a.name) LIKE lower(%(begins)s) THEN 0.85 ELSE 0 END) AS sim
    FROM mb_artist a
    WHERE lower(a.name) %% lower(%(q)s) OR lower(a.name) LIKE lower(%(begins)s)
    UNION ALL
    SELECT a.id, a.gid::text, a.name, a.comment,
           similarity(lower(al.name), lower(%(q)s)) AS sim
    FROM mb_artist_alias al JOIN mb_artist a ON a.id = al.artist
    WHERE lower(al.name) %% lower(%(q)s)
),
top AS (
    SELECT DISTINCT ON (id) id, gid, name, comment, sim
    FROM cand ORDER BY id, sim DESC
),
records AS (
    SELECT acn.artist AS id, COUNT(DISTINCT rg.id) AS n
    FROM top JOIN mb_artist_credit_name acn ON acn.artist = top.id
    JOIN mb_release_group rg ON rg.artist_credit = acn.artist_credit
    GROUP BY acn.artist
),
pool AS (
    SELECT top.*, COALESCE(records.n, 0) AS rg_count
    FROM top LEFT JOIN records USING (id)
    ORDER BY sim DESC, rg_count DESC, name, id LIMIT %(limit)s
)
SELECT t.gid, t.name, {mb_latin_name("m", "t.name")} AS latin,
       t.comment, t.sim, t.rg_count, am.artist_id::text AS local_artist_id
FROM pool t
JOIN mb_artist m ON m.id = t.id
LEFT JOIN artist_mbids am ON am.mbid = t.gid::uuid
ORDER BY t.sim DESC, t.rg_count DESC, t.name, t.id
"""

# local_album_id via a correlated subselect, NOT a join: owned editions
# share one RG mbid across several albums rows and a join multiplies the
# result (Dark Side of the Moon came back four times).
_RG_SQL = """
WITH pool AS (
    SELECT rg.id, rg.gid::text AS gid, rg.name, rg.artist_credit,
           GREATEST(similarity(lower(rg.name), lower(%(q)s)),
                    CASE WHEN lower(rg.name) LIKE lower(%(begins)s) THEN 0.85 ELSE 0 END) AS sim,
           (SELECT COUNT(*) FROM mb_release r WHERE r.release_group = rg.id) AS n_rel
    FROM mb_release_group rg
    JOIN mb_release_group_primary_type pt ON pt.id = rg.type
        AND pt.name = ANY(%(allowed)s)
    WHERE (lower(rg.name) %% lower(%(q)s) OR lower(rg.name) LIKE lower(%(begins)s))
      AND NOT EXISTS (
          SELECT 1 FROM mb_release_group_secondary_type_join j
          JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type
          WHERE j.release_group = rg.id AND st.name = ANY(%(disq)s))
    ORDER BY sim DESC, n_rel DESC, rg.id LIMIT 50
)
SELECT t.gid, t.name, t.sim,
       ac.name AS credit,
       (SELECT a.gid::text FROM mb_artist_credit_name acn
        JOIN mb_artist a ON a.id = acn.artist
        WHERE acn.artist_credit = t.artist_credit AND acn.position = 0
        LIMIT 1) AS artist_gid,
       (SELECT LEAST(MIN(rc.date_year), MIN(ruc.date_year)) FROM mb_release r
        LEFT JOIN mb_release_country rc ON rc.release = r.id
        LEFT JOIN mb_release_unknown_country ruc ON ruc.release = r.id
        WHERE r.release_group = t.id) AS year,
       t.n_rel,
       (SELECT al.id::text FROM albums al
        WHERE al.musicbrainz_id = t.gid::uuid LIMIT 1) AS local_album_id
FROM pool t
JOIN mb_artist_credit ac ON ac.id = t.artist_credit
ORDER BY t.sim DESC, t.n_rel DESC, year NULLS LAST, t.id
LIMIT %(limit)s
"""


def available() -> bool:
    """FULL local dump — the search/browse/mint-locally authority.

    Deliberately NOT mb_backend.LOCAL_DUMP: that flag flips True after the
    first imported P2P slice (canon runs on partial data by design), and
    interactive search over a slice-partial world answers "not found" for
    every name it never saw — observed live ('sade' on a slice-holding
    dump-less node searched locally instead of asking a dump peer). The
    predicate is the loader's in-DB completion marker alone: a dump that
    lacks a table the wire format gained since still holds the catalogue,
    and asking a peer would mint that peer's rows into it."""
    from desktop.p2p import mb_asks
    return db_query_one(mb_asks.DUMP_HELD_SQL) is not None


def search(q: str, limit: int = 20) -> dict:
    """Artists + release groups matching `q` in the local dump, ranked by
    name similarity then by discography size / release count (the only
    popularity proxy the dump carries — the real Sade has 80 release
    groups, the Valencian punk namesake has 0)."""
    from desktop.p2p.mb_slice_queries import SHELF_NOT_SECONDARY, SHELF_PRIMARY
    begins = re.sub(r"([\\%_])", r"\\\1", q) + "%"
    artists = db_query(_ARTIST_SQL, {"q": q, "begins": begins, "limit": limit})
    albums = db_query(_RG_SQL, {"q": q, "begins": begins, "limit": limit,
                                "allowed": sorted(SHELF_PRIMARY),
                                "disq": sorted(SHELF_NOT_SECONDARY)})
    return {
        "artists": [{
            "gid": r["gid"],
            "name": r["name"],
            "latin": r["latin"],
            "comment": r["comment"],          # MB disambiguation line
            "rg_count": r["rg_count"],
            "similarity": round(float(r["sim"]), 2),
            "local_artist_id": r["local_artist_id"],
        } for r in artists],
        "albums": [{
            "gid": r["gid"],
            "title": r["name"],
            "artist": r["credit"],
            "artist_gid": r["artist_gid"],
            "year": r["year"],
            "cover_url": _CAA_FRONT_URL.format(rg=r["gid"]),
            "similarity": round(float(r["sim"]), 2),
            "local_album_id": r["local_album_id"],
        } for r in albums],
    }


def _fetch_remote_slice(artist_name: str) -> dict:
    """Pull one name's signed slice from peer sources and import it locally.

    Replicas first — the slice serve-order philosophy (spreads entry-load
    off the few dump nodes; a miss falls through to a full holder). After a
    successful import mb_backend.refresh() flips LOCAL_DUMP so the regular
    mint/discography path reads the freshly-landed rows.

    Returns {"ok": True} on import, else {"ok": False, "retry_after": s}
    where `retry_after` is set when a source was rate-limited — the UI says
    "busy, try again", with those seconds or a minute, whatever kept the slice
    from coming: "not in the dump" would be a lie about the catalog — or
    {"ok": False, "sharing_off": True}: P2P sharing is off, and no node is
    asked."""
    if not _sharing():
        return {"ok": False, "sharing_off": True}
    try:
        from desktop.api_client import BackendAPIClient
        from desktop.mb_slice_client import MBSliceClient
        from desktop.p2p.mb_slice_queries import name_key
    except ImportError as e:
        logger.warning(f"MB slice client unavailable in this runtime: {e}")
        return {"ok": False}
    from config import settings as app_settings
    from p2p_identity import peer_identity

    # In the one form the background stream sends every name in: MusicBrainz's
    # casing would tell a click from a drawn name.
    asked = name_key(artist_name)

    sources = remote_sources()
    ordered = ([s for s in sources if s.get("kind") == "replica"]
               + [s for s in sources if s.get("kind") == "dump"])
    identity = peer_identity(app_settings)
    retry_after = None
    for source in ordered:
        url = source["url"]
        api = BackendAPIClient(url, peer=identity, remote=True, expected_pubkey=source["node"])
        # The person's own lookup: what it brings serves this node alone.
        client = MBSliceClient(api, db_dsn=app_settings.database_url, source_node=url,
                               for_person=True)
        try:
            # The channel's key, pinned to the one the source was found
            # under, is who passed the slice on (the import records it
            # beside the author's).
            if api.get_health() is None:
                continue
            stats = client.run([asked])
            if stats.get("error"):
                if "retry_after" in stats:
                    retry_after = min(x for x in (retry_after, stats["retry_after"] or 60)
                                      if x is not None)
                continue
            if asked in (stats.get("missing") or []):
                continue
            client.finalize()          # ANALYZE the hot canon tables
            import mb_backend as mb
            mb.refresh()
            logger.info(f"MB remote mint: slice for {artist_name!r} via {url}")
            return {"ok": True}
        except Exception as e:
            logger.info(f"MB slice fetch via {url} failed: {e}")
        finally:
            try:
                client.close()
            except Exception:
                pass
    return {"ok": False, "retry_after": retry_after}


def _folded(name: str) -> str:
    """A name as identities fold it (uuid_utils.normalize: case, apostrophes,
    punctuation), and unaccented: how a person types an artist MusicBrainz
    writes with marks — "Bjork" for Björk, "Guns N Roses" for Guns N' Roses."""
    return normalize("".join(c for c in unicodedata.normalize("NFD", name or "")
                             if not unicodedata.combining(c)))


def _names_artist(name: str, data: dict) -> bool:
    """`name` — the result clicked, or the name the assistant was asked for —
    is MusicBrainz's name for the artist `data` or one of its aliases, both
    folded alike."""
    key = _folded(name)
    return bool(key) and any(_folded(s) == key for s in
                             [data["name"]] + [a["name"] for a in data["aliases"]] if s)


def mint(artist_gid: str, rg_gid: Optional[str] = None,
         artist_name: Optional[str] = None, asked_name: Optional[str] = None) -> dict:
    """Materialize an MB artist as phantom entities and return local ids
    for navigation.

    Same-name artists collapse onto one local row by design (the namesake
    model): the new mbid joins artist_mbids under the existing uuid5 row
    and album_artists.mbid attributes each album to its namesake. The
    'user' confidence marks an explicit user pick — ground truth, above
    every automatic tier. Idempotent end to end (ON CONFLICT + the
    discography sync's own skip logic).

    On a dump-less node the clicked artist's rows are acquired first via
    the P2P slice protocol (artist_name is the slice key — the protocol
    speaks names, and its closed-world answer delivers every namesake, so
    the clicked gid lands with them), and his own slice where MusicBrainz's
    name for him has none yet: a guest's bare row is no slice of his. The search result and the slice are
    then only a nomination: MusicBrainz is asked for the gid (the person
    waits a few seconds), and the artist is minted under MusicBrainz's own
    name; a merged gid mints its target.

    On every node an assistant's mint of a search's top result makes the
    artist only when MusicBrainz knows it by `asked_name`, the name the
    assistant was asked for, or an alias (case, accents and punctuation
    aside): the search is fuzzy, and its nearest name is another artist where
    the one asked for is not there. A click is held to the name clicked on a
    dump-less node alone, where another node said it: with the dump the gid is
    the dump's own, and an album's tile carries its whole credit for a name."""
    row = db_query_one(
        "SELECT name FROM mb_artist WHERE gid = %(g)s::uuid", {"g": artist_gid})
    if not row and artist_name and remote_sources():
        fetched = _fetch_remote_slice(artist_name)
        if fetched["ok"]:
            row = db_query_one(
                "SELECT name FROM mb_artist WHERE gid = %(g)s::uuid",
                {"g": artist_gid})
        elif fetched.get("sharing_off"):
            return {"status": "sharing_off"}
        else:
            # No node gave the artist's rows: that says nothing of the artist
            return {"status": "rate_limited", "retry_after": fetched.get("retry_after")}
    if not row:
        return {"status": "unknown_artist"}
    name = row["name"]
    from canon import confirm
    asked = asked_name or name
    if confirm.required():
        asked = asked_name or artist_name or name
        if not mb_answers.ask_now([("artist", artist_gid)], mb_answers.PRIORITY_PERSON,
                                  timeout=_CONFIRM_WAIT_S):
            return {"status": "rate_limited", "retry_after": _CONFIRM_RETRY_S}
        answer = mb_answers.answer("artist", artist_gid)
        data = mb_answers.artist(answer.target) if answer.known else None
        if data is None:
            return {"status": "unknown_artist"}
        artist_gid = answer.target
    else:
        data = {"name": name, "aliases": db_query("""
            SELECT al.name FROM mb_artist_alias al JOIN mb_artist a ON a.id = al.artist
             WHERE a.gid = %(g)s::uuid""", {"g": artist_gid})}
    if not _names_artist(asked, data):
        return {"status": "unknown_artist"}
    name = data["name"]
    from discography import _mb_source_covers
    if not _mb_source_covers(name) and remote_sources():
        # His row alone says nothing of his records: it came with a slice of
        # somebody he shares a credit with, or of another name of his. His own
        # is asked for now; where no node gives it the name waits in the pool,
        # and his page says so.
        _fetch_remote_slice(name)

    link = db_query_one(
        "SELECT artist_id::text AS aid FROM artist_mbids WHERE mbid = %(g)s::uuid",
        {"g": artist_gid})
    if link:
        artist_id = link["aid"]
    else:
        from transliterate import latinize
        from uuid_utils import artist_uuid
        artist_id = str(artist_uuid(name))
        db_execute(
            "INSERT INTO artists (id, name, name_latin) "
            "VALUES (%(id)s, %(n)s, %(nl)s) ON CONFLICT (id) DO NOTHING",
            {"id": artist_id, "n": name, "nl": latinize(name)})
        db_execute(
            "INSERT INTO artist_mbids (mbid, artist_id, confidence, name) "
            "VALUES (%(m)s::uuid, %(a)s::uuid, 'user', %(n)s) "
            "ON CONFLICT (mbid) DO NOTHING",
            {"m": artist_gid, "a": artist_id, "n": name})
        logger.info(f"MB mint: linked {name} ({artist_gid}) -> {artist_id}")

    from discography import sync_artist_discography
    stats = sync_artist_discography(artist_id, name, priority=mb_answers.PRIORITY_PERSON)

    out = {"status": stats.get("status", "success"),
           "artist_id": artist_id,
           "new_albums": stats.get("new", 0)}
    if rg_gid:
        alb = db_query_one(
            "SELECT id::text AS id FROM albums WHERE musicbrainz_id = %(rg)s::uuid LIMIT 1",
            {"rg": rg_gid})
        # None happens only if canon declined the group (e.g. it turned out
        # owned under another credit) — the client falls back to the artist.
        out["album_id"] = alb["id"] if alb else None
    return out
