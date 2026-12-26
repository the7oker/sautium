"""
Album detail endpoint.

Aggregates album-level metadata (title, year, who it is by, format
quality), top genre chips, the album description, and the full tracklist
with per-track audio features (key, mode, BPM) into a single roundtrip.

When an album has more than one variant (multiple rips/encodings/
masters of the same logical release), callers can pick a specific
variant via ``?variant_id=<id>``. Without it, the response takes the
best rip of every track across all variants (sql_queries.best_rip_order),
so a disc split over two folders still lists whole. The full variant
list is always returned so the UI can render a selector without a
second roundtrip, and ``selected_variant_id`` names the variant the
tracklist actually came from — null when the default drew on several.
"""

import re
import time
from typing import Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query

from db_pool import db_query, db_query_one
from desktop.p2p.mb_slice_queries import BANDCAMP_PAGE
from genre_queries import album_genre_chips
from playback import substitute
from playback.manager import active_hqp_endpoint
from playback.queue import reach_params
from sql_queries import (ALBUM_FILES, ARTIST_LATIN, ARTIST_OWNED, album_away, best_rip_order, loose_artist,
                         not_here_why, owned_rank, rip_quality, song_disc, song_order, song_place)


router = APIRouter(prefix="/api/albums", tags=["albums"])

# One file per song of an owned album (sql_queries.song_place): the pinned
# variant's, else the song's best copy across every variant — from both places
# files live (a local rip, a copy in an HQPlayer's library), the copy the
# active output plays natively first (owned_rank). The header (quality, duration, which variant
# is showing) and the tracklist all read THIS pick, so the badge and the
# variant pill can never describe another file than the one a row plays.
# `here`: the picked file opens now (sql_queries.HERE) — a track none of
# whose copies does keeps its best one as the row's (its length, its
# quality: "your copy"), one on a folder that does not answer before one a
# Rescan set away, and `why` names which.
_PICKED_FILES = f"""
    SELECT DISTINCT ON ({song_place('f')})
           f.id, f.location, f.track_id, f.album_variant_id, f.is_lossless,
           f.sample_rate, f.bit_depth, f.duration_seconds,
           f.disc, f.disc_number, f.track_number, f.raw_album, f.here, {not_here_why('f')} AS why
    FROM ({ALBUM_FILES}) f
    WHERE (%(vid)s::int IS NULL OR f.album_variant_id = %(vid)s::int)
    ORDER BY {song_place('f')}, {owned_rank('f')}, (f.absent_since IS NOT NULL), {best_rip_order('f')}
"""


def _disc_names(album: dict, params: dict) -> dict:
    """{disc: the name its files' tag gives it}, of an owned album whose discs
    are tagged each its own way ("Sunset"); empty for any other."""
    if len({t["disc_number"] for t in album["tracks"]}) < 2:
        return {}
    from canon.card_names import disc_names
    return disc_names(album["title"], album["credit"][0]["name"], {r["disc"]: r["tag"] for r in db_query(f"""
        WITH picked AS ({_PICKED_FILES})
        SELECT DISTINCT ON (1) {song_disc('p')} AS disc, p.raw_album AS tag
          FROM picked p WHERE {song_disc('p')} IS NOT NULL
         GROUP BY 1, 2 ORDER BY 1, count(*) DESC, 2""", params)})


def _refused_folder(file_ids: list) -> Optional[dict]:
    """The folder these files lie in where the system does not let this node
    read it ({name, reason}: the page says it as the Library's row does).
    None where one of them lies elsewhere: that one's disk is not connected."""
    import library_root
    from scanner import refused_prefixes
    refused = refused_prefixes()
    if not refused:
        return None
    under = db_query_one("""
        SELECT r.p FROM media_files mf
          LEFT JOIN unnest(%(refused)s::text[]) AS r(p) ON starts_with(mf.file_path, r.p)
         WHERE mf.id = ANY(%(ids)s::int[])
         ORDER BY r.p NULLS FIRST LIMIT 1""", {"refused": list(refused), "ids": file_ids})
    folder = under and under["p"] and next(
        (f for f in library_root.given() if f["path"].rstrip("/") + "/" == under["p"]), None)
    return {"name": library_root.folder_name(folder), "reason": refused[under["p"]]} if folder else None


def _buy_link(rg_mbid: Optional[str], artist_names: list) -> dict:
    """The Buy affordance of a phantom album, resolved from the local MB facts
    (docs/design/PHANTOM-DISCOVERY.md D5). Bandcamp is the only store the dump
    keeps (mb_dump_load._ROW_FILTERS). Four states:

      album   — a release of the group carries its Bandcamp page. The
                earliest-dated release wins and an /album/ page beats a
                /track/ page, so every node picks the same link.
      artist  — no release link, but a credited artist has a Bandcamp page
                (MB's artist-level `bandcamp` relationship). The link is the
                shop's /music grid, never the page MB stores: a shop's root
                redirects to whatever release the artist featured, which
                read as "Buy opened a different album" (Klaus Schulze,
                2026-09-17), and the grid is where the record is found.
      absent  — the local facts cover this record and name no page; the UI
                disables the button.
      unknown — the facts are not here: a carried phantom whose artist's
                slice has not landed, a record newer than the dump. The UI
                keeps its search fallback.

    "Covered" is discography._MB_SOURCE_COVERS_SQL's rule plus the url
    tables themselves: a dump node whose loader has not added them yet must
    not read its own gap as "not on Bandcamp". On a slice node every
    provenance row postdates migration 016, i.e. names a v3 slice that
    carried the url subtree.

    A person pays through this link. On a node whose MB rows came from
    slices the slice only proposes the page: MusicBrainz is asked — the
    page waits a moment for it — whether it lists that page for a release
    it files under this group, or that shop for an artist it credits on
    this group (_confirmed_buy), and a page it does not list for this
    album is never opened: the search stands in (unknown)."""
    row = db_query_one("""
        WITH rg AS (
            SELECT id, artist_credit
            FROM mb_release_group
            WHERE gid = %(rg)s::uuid
        ),
        release_date AS (
            SELECT d.release,
                   MIN(make_date(COALESCE(NULLIF(d.date_year, 0), 9999),
                                 COALESCE(d.date_month, 1),
                                 COALESCE(d.date_day, 1))) AS first_date
            FROM (SELECT release, date_year, date_month, date_day
                  FROM mb_release_country
                  UNION ALL
                  SELECT release, date_year, date_month, date_day
                  FROM mb_release_unknown_country) d
            WHERE d.release IN (SELECT r.id FROM mb_release r
                                JOIN rg ON r.release_group = rg.id)
            GROUP BY d.release
        ),
        release_pages AS (
            SELECT regexp_replace(u.url, '^http://', 'https://', 'i') AS url,
                   CASE WHEN u.url ~* '/album/' THEN 0
                        WHEN u.url ~* '/track/' THEN 1
                        ELSE 2 END AS kind,
                   rd.first_date, r.gid::text AS release_gid
            FROM rg
            JOIN mb_release r ON r.release_group = rg.id
            JOIN mb_l_release_url l ON l.entity0 = r.id
            JOIN mb_url u ON u.id = l.entity1
            LEFT JOIN release_date rd ON rd.release = r.id
            WHERE u.url ~* %(shop)s
        ),
        artist_pages AS (
            SELECT regexp_replace(u.url, '^https?://([^/]+).*$', 'https://\\1') || '/music' AS url,
                   acn.position, ma.gid::text AS artist_gid
            FROM rg
            JOIN mb_artist_credit_name acn ON acn.artist_credit = rg.artist_credit
            JOIN mb_artist ma ON ma.id = acn.artist
            JOIN mb_l_artist_url l ON l.entity0 = acn.artist
            JOIN mb_url u ON u.id = l.entity1
            WHERE u.url ~* %(shop)s
        ),
        album_pick AS (
            SELECT url, release_gid FROM release_pages
            ORDER BY kind, first_date NULLS LAST, url LIMIT 1
        ),
        artist_pick AS (
            SELECT url, artist_gid FROM artist_pages ORDER BY position, url LIMIT 1
        )
        SELECT (SELECT url FROM album_pick) AS album_url,
               (SELECT release_gid FROM album_pick) AS album_release,
               (SELECT url FROM artist_pick) AS artist_url,
               (SELECT artist_gid FROM artist_pick) AS artist_gid,
               EXISTS (SELECT 1 FROM rg) AS rg_known,
               ((EXISTS (SELECT 1 FROM user_settings
                         WHERE key = 'musicbrainz.db_version')
                 AND EXISTS (SELECT 1 FROM mb_url))
                OR EXISTS (SELECT 1 FROM mb_slice_fetches f
                           WHERE f.name_key IN (SELECT lower(btrim(n))
                                                  FROM unnest(CAST(%(names)s AS text[])) AS n))) AS covered
    """, {"rg": rg_mbid, "names": artist_names, "shop": BANDCAMP_PAGE})
    from canon import confirm
    if (row["album_url"] or row["artist_url"]) and confirm.required():
        return _confirmed_buy(row, rg_mbid)
    if row["album_url"]:
        return {"state": "album", "url": row["album_url"]}
    if row["artist_url"]:
        return {"state": "artist", "url": row["artist_url"]}
    if row["covered"] and row["rg_known"]:
        return {"state": "absent", "url": None}
    return {"state": "unknown", "url": None}


# How long an album page waits for MusicBrainz's answer about its Buy page
# (the person's own act goes first in the queue, one request a second).
_BUY_CHECK_S = 2.5


def _same_page(url: str) -> str:
    return re.sub(r"^http://", "https://", (url or "").strip(), flags=re.IGNORECASE).rstrip("/").lower()


def _shop(url: str) -> str:
    return (urlsplit(url or "").hostname or "").lower()


def _confirmed_buy(row: dict, rg_mbid: str) -> dict:
    """The slice's Buy page, opened only when MusicBrainz lists it for this
    album: the album page among the links of a release MusicBrainz files
    under this album's group, the shop among the links of an artist
    MusicBrainz credits on this group. A slice can hang any real release, or
    put any real artist at the head of the group's credit; MusicBrainz's own
    links for that release or artist prove nothing about this album.
    Anything MusicBrainz has not answered in time, or does not list, falls
    back to the search."""
    import mb_answers
    from canon import confirm
    deadline = time.monotonic() + _BUY_CHECK_S

    def settled(decide) -> bool:
        # Re-decided as answers arrive, within the one wait: a release names
        # its group only once answered, so the group may be asked after it.
        while True:
            asks = mb_answers.Asks(None, None, mb_answers.PRIORITY_PERSON)
            verdict = decide(asks)
            left = deadline - time.monotonic()
            if verdict is not confirm.WAIT or left <= 0 or not mb_answers.ask_now(
                    sorted(asks.missing), mb_answers.PRIORITY_PERSON, timeout=left):
                return bool(verdict)

    def album_page(asks):
        rel = confirm.release(row["album_release"], asks)
        if rel is confirm.WAIT:
            return confirm.WAIT
        if not rel.known or _same_page(row["album_url"]) not in {
                _same_page(u) for u in rel.data["urls"]}:
            return False
        return confirm.same("release_group", rg_mbid, rel.data["release_group"], asks)

    def artist_shop(asks):
        # Both asked in one round; the group is already answered when the
        # release above was MusicBrainz's release of it.
        art = confirm.artist(row["artist_gid"], asks)
        group = confirm.release_group(rg_mbid, asks)
        if art is confirm.WAIT or group is confirm.WAIT:
            return confirm.WAIT
        return (art.known and group.known
                and _shop(row["artist_url"]) in {_shop(u) for u in art.data["urls"]}
                and confirm.credited(group.data["credit"], [art.mbid]))

    if row["album_url"] and settled(album_page):
        return {"state": "album", "url": row["album_url"]}
    if row["artist_url"] and settled(artist_shop):
        return {"state": "artist", "url": row["artist_url"]}
    return {"state": "unknown", "url": None}


def _album_description(album_id: str) -> dict:
    """Album prose for the detail page, keyed per album but resolved across the
    release group: a remaster and its original are separate `albums` rows for
    one record, so a description written against either serves both. The
    album's own row wins when both exist; between equal-tier rows (several
    sources) the freshest does. `description` is the full text and opens with
    `description_summary` — the screen expands one into the other in place."""
    row = db_query_one("""
        WITH own AS (
            SELECT 0 AS tier, ad.summary, ad.content, ad.updated_at
            FROM album_descriptions ad
            WHERE ad.album_id = %(id)s::uuid
        ), sibling AS (
            SELECT 1 AS tier, ad.summary, ad.content, ad.updated_at
            FROM album_descriptions ad
            JOIN albums al ON al.id = ad.album_id
            WHERE al.musicbrainz_id = (SELECT musicbrainz_id
                                       FROM albums WHERE id = %(id)s::uuid)
              AND al.id <> %(id)s::uuid
        )
        SELECT summary, content
        FROM (SELECT * FROM own UNION ALL SELECT * FROM sibling) c
        ORDER BY tier, updated_at DESC
        LIMIT 1
    """, {"id": album_id})
    return {
        "description": (row["content"] if row else None),
        "description_summary": (row["summary"] if row else None),
    }


def _phantom_album(album_id: str) -> dict:
    """Album-detail payload for a PHANTOM (not-owned) album. Owned albums are
    served from their files (ALBUM_FILES); a phantom has none, so the
    tracklist comes from `album_tracks` (Phantom Discovery) with its MB length,
    the cover from `albums.cover_url` (Cover Art Archive hotlink), and its
    people from MusicBrainz's credit and the tracklist's. No quality / variant data — a phantom
    is not a rip. `is_owned=False` lets the UI swap Play/Queue for Listen/Buy."""
    album = db_query_one("""
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               al.cover_url,
               al.musicbrainz_id::text AS rg_mbid
        FROM albums al
        WHERE al.id = %(id)s::uuid
    """, {"id": album_id})
    if not album:
        raise HTTPException(status_code=404, detail="album not found")
    rg_mbid = album.pop("rg_mbid")

    album["is_owned"] = False
    album.update(_album_description(album_id))
    album["cover_id"] = None
    album["media_file_id"] = None
    album["quality"] = None
    # Streaming quality is PER-TRACK (lossless where a provider has it, lossy via the
    # YouTube fallback), so it can't be known without resolving the tracklist.
    # Left null; the album page fills the badge from /phantom-availability once it
    # knows the real mix — avoids briefly claiming "Lossless" for a mostly-lossy album.
    album["stream_quality"] = None
    album["variants"] = []
    album["selected_variant_id"] = None

    # Tracklist from album_tracks. No media_file_id (no local audio → rows are
    # display-only, playback via play-phantom-album), but bpm/key/mode DO appear
    # once a preview has streamed and the enricher analysed the track
    # (audio_features keyed by track_id, provenance = a stream-origin
    # analysis_sources row).
    album["tracks"] = db_query("""
        SELECT t.id::text AS track_id,
               NULL::int    AS media_file_id,
               t.title,
               atr.disc     AS disc_number,
               atr.position AS track_number,
               atr.length_ms / 1000.0 AS duration,
               af.bpm,
               af.key,
               af.mode
        FROM album_tracks atr
        JOIN tracks t ON t.id = atr.track_id
        LEFT JOIN audio_features af ON af.track_id = t.id
        WHERE atr.album_id = %(id)s::uuid
        ORDER BY atr.disc, atr.position
    """, {"id": album_id})

    # What a streamed row shows of its stream is the queue's, told on the
    # event stream (`slots`, playback.substitute.Lane.slots) — never this
    # payload's: a fetch's progress re-reads no album.
    album["total_duration"] = float(sum(t["duration"] or 0 for t in album["tracks"]))

    # Who the album is by: the header, the rows' own artists and the
    # "Artists on this album" row, as an owned album's (_album_people), from
    # MusicBrainz's credit read live. No Composer line: a phantom's tracks
    # carry no tags.
    credit = _phantom_credit(album_id, rg_mbid)
    _album_people(album, credit, owned=False)
    for t in album["tracks"]:
        t["composers"] = []
    album["composers"] = []

    # Album-grain genres, falling back to the header's first artist's genres
    # when the phantom album has none (the owned-album page's rule too).
    album["genres"] = album_genre_chips(album_id, _genre_artist(album))
    album["buy"] = _buy_link(rg_mbid, _credited_names(album, credit))
    return album


# The tracks an album's people are read over: every owned track of it (the
# header is the album's, whichever copy shows), or a phantom's tracklist; in
# the order the page lists them (`ord`, the first place a track takes), a
# track no shown row is after them all.
_ALBUM_TRACKS = """
    t AS (
        SELECT x.track_id, min(COALESCE(o.ord, 2147483647)) AS ord
          FROM (SELECT f.track_id FROM album_variants av
                  JOIN owned_files f ON f.album_variant_id = av.id
                 WHERE av.album_id = %(id)s::uuid AND %(owned)s
                UNION
                SELECT atr.track_id FROM album_tracks atr
                 WHERE atr.album_id = %(id)s::uuid AND NOT %(owned)s) x
          LEFT JOIN unnest(CAST(%(order)s AS uuid[])) WITH ORDINALITY AS o(track_id, ord)
            ON o.track_id = x.track_id
         GROUP BY x.track_id)"""

# Which names of the credit leave the header (ALBUM-CREDITS-1 Q1): a composer
# MusicBrainz writes before its ';' ("Johann Sebastian Bach; Shelley Katz")
# that the album's tags name as a composer and that performs on none of its
# tracks. A ';' composer the tags do not name keeps the credit whole.
_HEADER_SQL = f"""
    WITH {_ALBUM_TRACKS.strip()},
    cr AS (SELECT * FROM unnest(CAST(%(pos)s AS int[]), CAST(%(aid)s AS uuid[]))
                      AS cr(position, artist_id)),
    semi AS (SELECT min(position) AS p FROM unnest(CAST(%(pos)s AS int[]), CAST(%(joins)s AS text[]))
                                         AS j(position, join_phrase)
              WHERE join_phrase ~ ';')
    SELECT cr.position
      FROM cr
     WHERE cr.position <= (SELECT p FROM semi)
       AND EXISTS (SELECT 1 FROM track_credits tc JOIN t ON t.track_id = tc.track_id
                    WHERE tc.artist_id = cr.artist_id AND tc.role = 'composer')
       AND NOT EXISTS (SELECT 1 FROM track_artists ta JOIN t ON t.track_id = ta.track_id
                        WHERE ta.artist_id = cr.artist_id)"""

# An album with no credit (unbound, its group not known here, every name a
# composer): the one primary artist of its tracks, or of several the one on
# more than half of them; else none (the page writes "Various Artists").
_NO_CREDIT_SQL = f"""
    WITH {_ALBUM_TRACKS.strip()},
    p AS (SELECT ta.artist_id, count(*) AS n, min(t.ord) AS first
            FROM track_artists ta JOIN t ON t.track_id = ta.track_id
           WHERE ta.role = 'primary' GROUP BY ta.artist_id)
    SELECT a.id::text AS id, a.name
      FROM p JOIN artists a ON a.id = p.artist_id
     WHERE (SELECT count(*) FROM p) = 1 OR p.n * 2 > (SELECT count(*) FROM t)
     ORDER BY p.n DESC, p.first
     LIMIT 1"""

# Each track's own artists (primary, featured), the header's first in its
# order; `same` where they are the header's names exactly, or where every
# track has the same artists and all are the header's. And the album's
# artists (rule 4's row): the header's, in its order, then every artist of
# its tracks, most tracks first, ties in tracklist order. `shown`: the row is
# drawn — two artists or more.
_PEOPLE_SQL = f"""
    WITH {_ALBUM_TRACKS.strip()},
    h AS (SELECT artist_id, ord AS hpos
            FROM unnest(CAST(%(head)s AS uuid[])) WITH ORDINALITY AS h(artist_id, ord)),
    ta AS (SELECT ta.track_id, ta.artist_id, ta.role, t.ord
             FROM track_artists ta JOIN t ON t.track_id = ta.track_id
            WHERE ta.role IN ('primary', 'featured')),
    lines AS (
        SELECT ta.track_id::text AS track_id,
               array_agg(a.name ORDER BY h.hpos NULLS LAST, a.name) FILTER (WHERE ta.role = 'primary')
                   AS primary_names,
               array_agg(a.name ORDER BY h.hpos NULLS LAST, a.name) FILTER (WHERE ta.role = 'featured')
                   AS featured_names,
               bool_and(h.artist_id IS NOT NULL)
                   AND count(DISTINCT ta.artist_id) = %(head_n)s AS same,
               bool_and(h.artist_id IS NOT NULL) AS within,
               array_agg(DISTINCT ta.role::text || ta.artist_id::text) AS who
          FROM ta JOIN artists a ON a.id = ta.artist_id
          LEFT JOIN h ON h.artist_id = ta.artist_id
         GROUP BY ta.track_id),
    -- Every track by the same artists, all of them the header's ("Stalker":
    -- Robert Rich on each, the header Robert Rich & B. Lustmord): saying it
    -- on every row repeats one fact (the design session, 2026-12-07). One
    -- track is no repetition: a single by A under "A & B" says A
    uniform AS (
        SELECT count(*) > 1 AND count(DISTINCT who) = 1 AND bool_and(within)
               AND count(*) = (SELECT count(*) FROM t) AS quiet
          FROM lines),
    members AS (
        SELECT artist_id, 0 AS grp, hpos AS k1, 0 AS k2 FROM h
        UNION ALL
        SELECT artist_id, 1, -count(DISTINCT track_id), min(ord)
          FROM ta WHERE artist_id NOT IN (SELECT artist_id FROM h)
         GROUP BY artist_id),
    row_ AS (
        SELECT a.id::text AS id, a.name, {ARTIST_LATIN} AS latin, {ARTIST_OWNED} AS is_owned,
               m.grp, m.k1, m.k2, count(*) OVER () >= 2 AS shown
          FROM members m JOIN artists a ON a.id = m.artist_id)
    SELECT 'line' AS kind, track_id AS id, NULL AS name, NULL AS latin, primary_names, featured_names,
           same OR (SELECT quiet FROM uniform) AS same,
           NULL::boolean AS is_owned, NULL::boolean AS shown, 0 AS grp, 0::bigint AS k1, 0::bigint AS k2
      FROM lines
    UNION ALL
    SELECT 'artist', id, name, latin, NULL, NULL, NULL, is_owned, shown, grp, k1, k2 FROM row_
    ORDER BY kind, grp, k1, k2, name"""


def _album_people(album: dict, credit: list, owned: bool) -> list:
    """What the page names of the album's people (ALBUM-CREDITS-1, B-278):
    `credit`, the header — MusicBrainz's credit of the album, name by name
    with its joins ({id, name, join}; id null for a special-purpose name and
    a phantom's name with no row: text, opening nothing), composers per Q1
    out, or the no-credit header; each track's `artists` where they are not
    the header's names ({primary, featured} names, else null); `artists`,
    the "Artists on this album" row ({id, name, latin, is_owned}, empty under two).
    `credit` holds the credit's rows: position, name, join_phrase, artist_id.
    Returns the ids of the album's artists — the row's, before its cut."""
    base = {"id": album["id"], "owned": owned, "order": [t["track_id"] for t in album["tracks"]]}
    dropped = set()
    if credit:
        dropped = {r["position"] for r in db_query(_HEADER_SQL, {
            **base, "pos": [c["position"] for c in credit], "aid": [c["artist_id"] for c in credit],
            "joins": [c["join_phrase"] for c in credit]})}
    header = []
    for c in credit:
        if c["position"] in dropped:
            continue
        header.append({"id": c["artist_id"], "name": c["name"], "join": c["join_phrase"]})
    if credit and header and credit[-1]["position"] in dropped:
        # the last name left: the previous one takes its join (none)
        header[-1]["join"] = credit[-1]["join_phrase"]
    if not header:
        pick = db_query_one(_NO_CREDIT_SQL, base)
        header = ([{"id": pick["id"], "name": pick["name"], "join": ""}] if pick
                  else [{"id": None, "name": "Various Artists", "join": ""}])
    album["credit"] = header
    head = list(dict.fromkeys(h["id"] for h in header if h["id"]))
    # a header name with no artist here (a phantom's) is still a name no
    # track's artists are: they are never "the header's" then
    rows = db_query(_PEOPLE_SQL, {**base, "head": head, "head_n": len(head) + sum(1 for h in header if not h["id"])})
    lines = {r["id"]: r for r in rows if r["kind"] == "line"}
    for t in album["tracks"]:
        line = lines.get(t["track_id"])
        t["artists"] = (None if line is None or line["same"]
                        else {"primary": line["primary_names"] or [], "featured": line["featured_names"] or []})
    members = [r for r in rows if r["kind"] == "artist"]
    album["artists"] = [{"id": r["id"], "name": r["name"], "latin": r["latin"], "is_owned": r["is_owned"]}
                        for r in members if r["shown"]]
    return [r["id"] for r in members]


def _genre_artist(album: dict) -> Optional[str]:
    """Whose genres an album with none of its own borrows: the header's first
    artist with a row; none for "Various Artists"."""
    return next((h["id"] for h in album["credit"] if h["id"]), None)


def _credited_names(album: dict, credit: list) -> list:
    """The names the Buy link's coverage is read by: every name of
    MusicBrainz's credit, as credited and as MusicBrainz names the artist;
    else the header's."""
    names = [n for c in credit for n in (c["name"], c.get("mb_name")) if n]
    return names or [h["name"] for h in album["credit"] if h["id"]]


def _owned_credit(album_id: str) -> list:
    """An owned album's derived credit (album_credits) of its current group."""
    return db_query("""
        SELECT ac.position, ac.name, ac.join_phrase, ac.artist_id::text AS artist_id
          FROM album_credits ac
          JOIN albums al ON al.id = ac.album_id AND al.musicbrainz_id = ac.release_group
         WHERE ac.album_id = %(id)s::uuid
         ORDER BY ac.position""", {"id": album_id})


def _phantom_credit(album_id: str, rg_mbid: Optional[str]) -> list:
    """A phantom album's credit, read live as the derive reads an owned one's:
    the dump's, or a kept answer; nothing asked, nothing minted."""
    if not rg_mbid:
        return []
    from credits import album_credit_live
    performers = {r["artist_id"]: r["name"] for r in db_query("""
        SELECT DISTINCT a.id::text AS artist_id, a.name FROM album_tracks atr
          JOIN track_artists ta ON ta.track_id = atr.track_id
          JOIN artists a ON a.id = ta.artist_id
         WHERE atr.album_id = %(id)s::uuid""", {"id": album_id})}
    return [{"position": r["position"], "name": r["name"], "join_phrase": r["join_phrase"] or "",
             "artist_id": r["artist_id"], "mb_name": r["mb_name"]}
            for r in album_credit_live(album_id, rg_mbid, performers)]


def _composer_lines(album: dict, artists: list) -> None:
    """Who wrote the shown tracks (track_credits, CREDITS-1-DESIGN §3.2):
    `composers` on the album, the ones every shown track has, in the order
    their files name them; `composers` on a track, its own others. Nothing
    for an album none of whose files names a composer, nor for one whose
    composers are all among its own `artists` (_album_people: the header's
    and its tracks' — a singer-songwriter's record says nothing twice,
    ALBUM-CREDITS-1 rule 8)."""
    tids = sorted({t["track_id"] for t in album["tracks"]})
    if not tids:
        album["composers"] = []
        return
    rows = db_query("""
        WITH c AS (
            SELECT tc.track_id, tc.artist_id, min(tc.position) AS position
              FROM track_credits tc
             WHERE tc.track_id = ANY(%(t)s::uuid[]) AND tc.role = 'composer'
             GROUP BY tc.track_id, tc.artist_id),
        every AS (
            SELECT artist_id, min(position) AS position FROM c
             GROUP BY artist_id HAVING count(*) = cardinality(%(t)s::uuid[]))
        SELECT NULL AS track_id, a.id::text AS id, a.name, every.position
          FROM every JOIN artists a ON a.id = every.artist_id
        UNION ALL
        SELECT c.track_id::text, a.id::text, a.name, c.position
          FROM c JOIN artists a ON a.id = c.artist_id
         WHERE c.artist_id NOT IN (SELECT artist_id FROM every)
        ORDER BY track_id NULLS FIRST, position, name
    """, {"t": tids})
    album["composers"] = [{"id": r["id"], "name": r["name"]} for r in rows if r["track_id"] is None]
    if set(c["id"] for c in album["composers"]) <= set(artists):
        album["composers"] = []
    own: dict = {}
    for r in rows:
        if r["track_id"] is not None:
            own.setdefault(r["track_id"], []).append({"id": r["id"], "name": r["name"]})
    for t in album["tracks"]:
        t["composers"] = own.get(t["track_id"], [])


@router.get("/{album_id}")
def get_album(
    album_id: str,
    variant_id: int | None = Query(None),
) -> dict:
    # A phantom (not-owned) album has no album_variants/media_files; serve its
    # tracklist from album_tracks instead of the rip-based queries below.
    if not db_query_one(
        "SELECT 1 AS ok FROM album_variants WHERE album_id = %(id)s::uuid LIMIT 1",
        {"id": album_id},
    ):
        return _phantom_album(album_id)

    if variant_id is not None:
        owner = db_query_one("""
            SELECT 1 AS ok FROM album_variants
            WHERE id = %(vid)s AND album_id = %(aid)s::uuid
        """, {"vid": variant_id, "aid": album_id})
        if not owner:
            raise HTTPException(
                status_code=404,
                detail="variant not found for this album",
            )

    hqp_id = active_hqp_endpoint()
    params = {"id": album_id, "vid": variant_id, "hqp_id": hqp_id, **reach_params()}

    album = db_query_one(f"""
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               (SELECT mf.cover_id::text
                FROM media_files mf
                JOIN album_variants av ON av.id = mf.album_variant_id
                WHERE av.album_id = al.id
                  AND (%(vid)s::int IS NULL OR av.id = %(vid)s::int)
                  AND mf.cover_id IS NOT NULL
                LIMIT 1) AS cover_id,
               (SELECT mf2.id
                FROM media_files mf2
                JOIN album_variants av2 ON av2.id = mf2.album_variant_id
                WHERE av2.album_id = al.id
                  AND (%(vid)s::int IS NULL OR av2.id = %(vid)s::int)
                ORDER BY (COALESCE(mf2.absent_since, av2.absent_since) IS NOT NULL), mf2.disc_number, mf2.track_number
                LIMIT 1) AS media_file_id,
               -- The external cover (Cover Art Archive, by release group) only
               -- where no file here carries one: an album held only in the
               -- HQPlayer's library has no bytes to extract art from.
               CASE WHEN NOT EXISTS (SELECT 1 FROM media_files mf3
                                     JOIN album_variants av3 ON av3.id = mf3.album_variant_id
                                     WHERE av3.album_id = al.id AND mf3.cover_id IS NOT NULL)
                    THEN al.cover_url END AS cover_url,
               {loose_artist('al')} AS loose_artist_id
        FROM albums al
        WHERE al.id = %(id)s::uuid
    """, params)

    if not album:
        raise HTTPException(status_code=404, detail="album not found")
    # An artist's loose tracks (SINGLES-1 §3.5): no positions — each
    # folder's numbers are its own — so A–Z, and no copy to pick: its
    # copies are folders, not editions
    params["loose"] = album["loose_artist_id"] is not None

    # Quality + total duration over the picked files (one per track, so a
    # second variant never double-counts). `variant_id` is the one variant
    # every picked file came from, NULL when the default mixed several.
    qrow = db_query_one(f"""
        WITH picked AS ({_PICKED_FILES})
        SELECT {rip_quality('BOOL_OR(is_lossless)',
                            'MAX(sample_rate) FILTER (WHERE is_lossless)',
                            'MAX(bit_depth) FILTER (WHERE is_lossless)')} AS quality,
               SUM(duration_seconds)         AS total_duration,
               CASE WHEN COUNT(DISTINCT album_variant_id) = 1
                    THEN MIN(album_variant_id) END AS variant_id
        FROM picked
    """, params)
    album["quality"] = qrow["quality"]
    album["total_duration"] = float(qrow["total_duration"] or 0)

    # Tracklist of the picked files, ordered by disc / track number. Every
    # track gets a row even when no variant covers the whole album (a disc
    # per folder, a rip missing a bonus track).
    album["tracks"] = db_query(f"""
        WITH picked AS ({_PICKED_FILES})
        SELECT t.id::text AS track_id,
               CASE WHEN p.location = 'local' THEN p.id END AS media_file_id,
               CASE WHEN p.location = 'hqplayer' THEN p.id END AS hqp_file_id,
               p.location::text AS location,
               t.title,
               CASE WHEN NOT %(loose)s THEN {song_disc('p')} END AS disc_number,
               CASE WHEN NOT %(loose)s THEN p.track_number END AS track_number,
               p.duration_seconds AS duration,
               p.here,
               p.why,
               af.bpm,
               af.key,
               af.mode
        FROM picked p
        JOIN tracks t ON t.id = p.track_id
        LEFT JOIN audio_features af ON af.track_id = t.id
        ORDER BY {song_order('p', 't.title', '%(loose)s')}
    """, params)
    # An album no picked file of which opens here now — its disk out, its
    # copy away — is still the owner's: `away` says why and whether this
    # node streams it meanwhile (what the play routes ask); `away_part` the
    # same where only some of its tracks are out. `refused`: the folder that
    # is there and that the system does not let this node read.
    # Whether the album is away is one definition (sql_queries.album_away),
    # the tiles' too; which of its tracks are out is each row's own `here`.
    whole = db_query_one(f"SELECT {album_away('%(id)s::uuid', '%(vid)s::int')} AS why", params)["why"]
    out = [t for t in album["tracks"] if not t["here"]]
    unread = [t["media_file_id"] for t in out if t["why"] != "away"]
    refused = _refused_folder(unread) if unread else None
    reach = ({"why": "refused" if refused else "disk" if unread else "away", "refused": refused,
              "streams": substitute.streams()} if out else None)
    album["away"] = reach if whole else None
    album["away_part"] = reach if out and not whole else None
    # Who the album is by (_album_people): the header, always album-level —
    # whichever copy shows — the rows' own artists, the artists' row; the
    # Composer line names no one of them (rule 8)
    _composer_lines(album, _album_people(album, _owned_credit(album_id), owned=True))
    album["disc_names"] = _disc_names(album, params)
    # Album-grain genres (deduped across filetag/mb, ranked by count), falling
    # back to the header's first artist's genres when the album has none — the
    # same rule the phantom-album page uses, so both render identically.
    album["genres"] = album_genre_chips(album_id, _genre_artist(album))

    # The variants offered for picking, always returned (UI hides the
    # selector when len == 1), best first — the rank the default pick uses
    # per track. They follow the output: when the HQPlayer that is the output
    # holds this album, its copies are the choice (one, usually — the pill
    # then has nothing to pick); otherwise the local rips, never a copy at an
    # HQPlayer that is not playing. Each says whether it is away (a Rescan
    # found none of its files) and whether a file of it opens here now — the
    # album's own rule over that copy alone. A copy that does not open is no
    # choice beside one that does (B-213, the owner's 2026-11-30: a copy on a
    # disk that is out offered beside the SSD's); with none that opens, every
    # copy stays and streams as before. The pinned one stays whatever it is,
    # so the pill can always take the page back.
    album["variants"] = db_query(f"""
        WITH here AS (
            SELECT 1 FROM album_variants
            WHERE album_id = %(id)s::uuid AND location = 'hqplayer'
              AND hqp_endpoint_id = %(hqp_id)s
            LIMIT 1),
        offered AS (
            SELECT av.id AS variant_id,
                   av.location::text AS location,
                   av.hqp_endpoint_id,
                   av.sample_rate,
                   av.bit_depth,
                   av.is_lossless,
                   av.directory_path,
                   av.arrived_at,
                   av.absent_since IS NOT NULL AS away,
                   {album_away('av.album_id', 'av.id')} IS NULL AS here,
                   (SELECT mf.id FROM media_files mf
                    WHERE mf.album_variant_id = av.id
                    ORDER BY (mf.absent_since IS NOT NULL), mf.disc_number, mf.track_number
                    LIMIT 1) AS first_media_file_id,
                   COALESCE((SELECT mf.file_format::text FROM media_files mf
                             WHERE mf.album_variant_id = av.id LIMIT 1),
                            (SELECT hf.file_format::text FROM hqp_library_files hf
                             WHERE hf.album_variant_id = av.id LIMIT 1)) AS file_format,
                   ROW_NUMBER() OVER (ORDER BY (av.absent_since IS NOT NULL),
                                               {best_rip_order('av')}) AS rank
            FROM album_variants av
            WHERE av.album_id = %(id)s::uuid
              AND CASE WHEN EXISTS (SELECT 1 FROM here)
                       THEN av.location = 'hqplayer'
                            AND av.hqp_endpoint_id = %(hqp_id)s
                       ELSE av.location = 'local' END)
        SELECT variant_id, location, hqp_endpoint_id, sample_rate, bit_depth,
               is_lossless, directory_path, arrived_at, away, here,
               first_media_file_id, file_format
        FROM (SELECT o.*, BOOL_OR(o.here) OVER () AS one_opens FROM offered o) v
        WHERE here OR NOT one_opens OR variant_id = %(vid)s::int
        ORDER BY rank
    """, params)
    # A copy held at an HQPlayer says whose: two rips on the same box read
    # alike otherwise, and one of them was taken for a stream (2026-09-28).
    held = {v["hqp_endpoint_id"] for v in album["variants"] if v["hqp_endpoint_id"]}
    if held:
        import hqp_library
        labels = {r["id"]: hqp_library.label(r["name"], r["product"]) for r in db_query(
            "SELECT id, name, product FROM hqp_endpoints WHERE id = ANY(%(ids)s)", {"ids": list(held)})}
        for v in album["variants"]:
            v["hqp_label"] = labels.get(v["hqp_endpoint_id"])
    # A local copy says the folder of the library it lies in, by the name the
    # folder list gives it (a disk's label, never its UUID): two copies on
    # two disks read apart (LIBRARY-FOLDERS-1 §5) — and whether the system
    # does not let this node read that folder (scanner.folder_refused)
    import library_root
    from scanner import folder_refused
    folders = library_root.given()
    for v in album["variants"]:
        if v["location"] == "local":
            folder = next((f for f in folders if library_root._under(v["directory_path"], f["path"])), None)
            v["folder"] = library_root.folder_name(folder) if folder else None
            v["refused"] = bool(folder and folder_refused(folder["path"]))
    album["selected_variant_id"] = (variant_id if variant_id is not None
                                    else qrow["variant_id"])
    album["is_owned"] = True
    album.update(_album_description(album_id))

    return album


@router.get("/{album_id}/similar")
def get_similar_albums(
    album_id: str,
    limit: int = Query(12, ge=1, le=50),
    exclude_same_artist: bool = Query(False),
    min_similarity: float = Query(0.6, ge=0.0, le=1.0),
) -> dict:
    """Audio-similar albums (CLAP, one-to-one assignment scoring).

    Computed per view (~0.3s in the FastAPI threadpool; the shelf loads async)
    — the old read-through cache fossilised (new rips never joined old albums'
    neighbour lists) and silently served a dead embedding space after the mean
    flip. Owned neighbours and phantom ones whose analysis covers their own
    tracklist but for 1–2 tracks (album_similarity, B-395) rank together
    purely by similarity; tiles hydrate via the shared phantom-aware hydrator, so a phantom neighbour
    renders with its CAA cover and routes to the streamable album page.
    The place's switch keeping it to the library: his own albums alone,
    whichever album the page is (PHANTOM-PLACES-1).
    """
    from album_similarity import compute_similar
    from routers.settings import phantoms_shown

    cap = limit * 3 if exclude_same_artist else limit
    rows = [
        {"album_id": r["similar_album_id"], "sim": r["score"]}
        for r in compute_similar(album_id, phantoms_shown("similar_albums"))
        if r["score"] >= min_similarity
    ][:cap]
    if not rows:
        return {"results": []}

    from entity_hydration import hydrate_albums
    sim = {r["album_id"]: round(r["sim"], 4) for r in rows}
    tiles = hydrate_albums([r["album_id"] for r in rows])   # phantom-aware, order-preserving

    if exclude_same_artist:
        src = db_query_one("""
            SELECT a.name
            FROM track_artists ta
            JOIN artists a ON a.id = ta.artist_id
            WHERE ta.role = 'primary' AND ta.track_id IN (
                SELECT mf.track_id FROM owned_files mf
                JOIN album_variants av ON av.id = mf.album_variant_id WHERE av.album_id = %(id)s::uuid
                UNION
                SELECT atr.track_id FROM album_tracks atr WHERE atr.album_id = %(id)s::uuid)
            GROUP BY a.name ORDER BY COUNT(*) DESC LIMIT 1
        """, {"id": album_id})
        if src and src.get("name"):
            tiles = [t for t in tiles if t.get("artist") != src["name"]]

    for t in tiles:
        t["similarity"] = sim.get(t["album_id"])
    return {"results": tiles[:limit]}
