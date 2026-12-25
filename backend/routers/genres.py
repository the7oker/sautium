"""
Genre detail endpoint.

Aggregates everything the Genre screen needs in a single roundtrip:
identity (id + name), description (preferring summary; falls back to
content), a representative album cover (most-tracks-in-genre as a soft
proxy for "iconic for this genre in *your* library"), and the first
page of the artist list ranked by relevance — Last.fm weight, then primary
track count in this genre, then local play count — with the whole list's
size; the rest of the list comes at "See all" (/{id}/artists).
"""

from fastapi import APIRouter, HTTPException, Query

from db_pool import db_query, db_query_one
from playback.manager import active_hqp_endpoint
from sql_queries import ARTIST_LATIN, ARTIST_OWNED_SET, HERE, best_rip_order, owned_rank


router = APIRouter(prefix="/api/genres", tags=["genres"])


@router.get("")
def top_genres(limit: int = 14) -> dict:
    """Top genres by owned-album coverage — the Discovery filter panel's quick
    chips (the full 500+ owned-genre list is reachable via typeahead search)."""
    rows = db_query("""
        SELECT g.id::text AS genre_id, g.name AS genre,
               COUNT(DISTINCT ag.album_id) AS album_count
        FROM genres g
        JOIN album_genres ag ON ag.genre_id = g.id
        JOIN album_variants av ON av.album_id = ag.album_id
        GROUP BY g.id, g.name
        ORDER BY COUNT(DISTINCT ag.album_id) DESC
        LIMIT %(limit)s
    """, {"limit": min(int(limit), 40)})
    return {"genres": rows}


# The artists shown with the page; the rest come at "See all"
# (GET /{genre_id}/artists). The stat line counts the whole cohort.
ARTISTS_SHOWN = 60

# An artist is in the genre — the artist page's rule (genre_queries), so
# artist-X-on-genre-Y and genre-Y-on-artist-X agree — if either:
#   * a Last.fm artist tag that names the genre (tags.name_key = genres.name_key:
#     "nu-jazz" is "Nu Jazz") weighs >= 10, the signal the artist hero's chips
#     read; or
#   * the artist is primary on >= 5 owned tracks on albums tagged with the genre
#     (album_genres), which finds niche artists Last.fm tags weakly.
# Ranked by the Last.fm weight, then those tracks, then local plays, then name.
#
# Every owned-side read is driven from the owned files (owned_primary, about
# 1 % of the tracks), never from the cohort: a tagged phantom artist's
# discography is in track_artists, and walking it from the artist read 450 k
# rows for Electronic on the master's copy. is_owned is the product's one rule
# (ARTIST_OWNED_SET): a composer or an artist MusicBrainz credits an owned
# album to is owned here as on his own page. `phantoms` false (the place's
# switch, routers.settings.phantoms_shown) keeps the owned artists alone,
# before the page's cut and its count: his own fill the grid, and the stat
# line counts what the grid holds.
_COHORT_CTES = """
    WITH g AS (
        SELECT id, name_key FROM genres WHERE id = %(id)s::uuid
    ),
    via_tag AS (
        SELECT at.artist_id, MAX(at.weight) AS weight
          FROM tags tg
          JOIN artist_tags at ON at.tag_id = tg.id
         WHERE tg.name_key = (SELECT name_key FROM g) AND at.weight >= 10
         GROUP BY at.artist_id
    ),
    owned_primary AS MATERIALIZED (
        SELECT f.track_id, f.album_variant_id, ta.artist_id
          FROM owned_files f
          JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
    ),
    via_track AS (
        SELECT gt.artist_id, COUNT(*) AS track_count,
               COALESCE(SUM(lps.play_count), 0) AS plays
          FROM (SELECT DISTINCT op.artist_id, op.track_id
                  FROM owned_primary op
                  JOIN album_variants av ON av.id = op.album_variant_id
                  JOIN album_genres ag ON ag.album_id = av.album_id
                                      AND ag.genre_id = (SELECT id FROM g)) gt
          LEFT JOIN local_play_stats lps ON lps.track_id = gt.track_id
         GROUP BY gt.artist_id
        HAVING COUNT(*) >= 5
    ),
    cohort AS MATERIALIZED (
        SELECT COALESCE(vt.artist_id, vk.artist_id) AS artist_id,
               COALESCE(vt.weight, 0) AS weight,
               COALESCE(vk.track_count, 0) AS track_count,
               COALESCE(vk.plays, 0) AS plays
          FROM via_tag vt FULL JOIN via_track vk ON vk.artist_id = vt.artist_id
    )"""

# The stat line's tracks and albums: the cohort's primary owned output, which
# says more than the tracks tagged with the genre where Last.fm's artist tags
# are the stronger signal (older and niche genres).
_COUNTS_CTE = """,
    counts AS (
        SELECT COUNT(DISTINCT op.track_id) AS tracks, COUNT(DISTINCT av.album_id) AS albums
          FROM owned_primary op
          JOIN cohort c ON c.artist_id = op.artist_id
          JOIN album_variants av ON av.id = op.album_variant_id
    )"""


def _page_sql(with_counts: bool) -> str:
    counts_cte, counts_cols, counts_join = (
        (_COUNTS_CTE, ", k.tracks, k.albums", " CROSS JOIN counts k") if with_counts else ("", "", ""))
    return f"""{_COHORT_CTES}{counts_cte},
    owned AS ({ARTIST_OWNED_SET}),
    page AS (
        SELECT c.artist_id, a.name, c.weight, c.track_count, c.plays,
               o.artist_id IS NOT NULL AS is_owned, COUNT(*) OVER () AS total
          FROM cohort c JOIN artists a ON a.id = c.artist_id
          LEFT JOIN owned o ON o.artist_id = c.artist_id
         WHERE %(phantoms)s OR o.artist_id IS NOT NULL
         ORDER BY c.weight DESC, c.track_count DESC, c.plays DESC, a.name, c.artist_id
         LIMIT %(limit)s OFFSET %(offset)s
    )
    SELECT p.artist_id::text AS id, p.name, {ARTIST_LATIN} AS latin,
           p.weight::int AS weight, p.track_count::int AS track_count,
           p.plays::int AS plays, p.is_owned,
           p.total{counts_cols}
      FROM page p JOIN artists a ON a.id = p.artist_id{counts_join}
     ORDER BY p.weight DESC, p.track_count DESC, p.plays DESC, p.name, p.artist_id
"""


_PAGE_SQL = _page_sql(False)
_FIRST_PAGE_SQL = _page_sql(True)


def _cohort(genre_id: str, limit, offset: int, with_counts: bool = False) -> dict:
    """A page of the genre's artists ({id, name, latin, weight, track_count, plays,
    is_owned}) from `offset`, `limit` None for all the rest; with_counts adds
    the cohort's size and its owned tracks and albums (the stat line)."""
    from routers.settings import phantoms_shown
    rows = db_query(_FIRST_PAGE_SQL if with_counts else _PAGE_SQL,
                    {"id": genre_id, "limit": limit, "offset": offset,
                     "phantoms": phantoms_shown("genre_artists")})
    first = rows[0] if rows else {}
    out = {"artists": [{k: r[k] for k in ("id", "name", "latin", "weight", "track_count", "plays", "is_owned")}
                       for r in rows]}
    if with_counts:
        out.update(artist_count=int(first.get("total") or 0),
                   track_count=int(first.get("tracks") or 0),
                   album_count=int(first.get("albums") or 0))
    return out


@router.get("/{genre_id}")
def get_genre(genre_id: str) -> dict:
    genre = db_query_one("""
        SELECT g.id::text AS id, g.name
        FROM genres g
        WHERE g.id = %(id)s::uuid
    """, {"id": genre_id})
    if not genre:
        raise HTTPException(status_code=404, detail="genre not found")

    desc = db_query_one("""
        SELECT summary, content, source, url
        FROM genre_descriptions
        WHERE genre_id = %(id)s::uuid
        ORDER BY
            CASE WHEN summary IS NOT NULL THEN 0 ELSE 1 END,
            updated_at DESC
        LIMIT 1
    """, {"id": genre_id})
    genre["description"] = (desc and (desc["summary"] or desc["content"])) or None
    # Last.fm's text for this genre, asked now if it is due (lastfm.ask_genre,
    # LASTFM-LAZY-1): the open page hears its end over /api/events ('artist')
    import lastfm
    asked = lastfm.ask_genre(genre_id, genre["name"])
    genre["text_pending"] = asked == "pending"
    genre["text_later"] = asked == "later" and not genre["description"]
    # The Last.fm tag page behind the description, the artist ranking and the
    # popular tracks — the credit link clause 2.7 of the API terms requires.
    genre["lastfm_url"] = desc["url"] if desc else None
    # Last.fm's notices under the text, as under an artist's bio
    genre["text_notice"] = (desc and lastfm.bio_notice(desc["summary"], desc["content"])) or None

    # The hero banner shows the photo of the top-ranked artist —
    # picked at render time from genre["artists"][0] on the
    # frontend. No precomputed cover_id needed; /api/covers/photo
    # picks the photo lazily (artist_photo) on its first showing.

    genre.update(_cohort(genre_id, ARTISTS_SHOWN, 0, with_counts=True))

    # Popular tracks for this genre — hybrid rank weighted by how
    # strongly each track belongs to the genre.
    #
    #   relevance = max(
    #       direct  : 1.0 if track is tagged with the genre,
    #       indirect: artist_tags.weight / 100,
    #   )
    #
    # Tracks with relevance = 0 are dropped (artist isn't in the
    # cohort). Surviving tracks rank in two tiers, mirroring the
    # artist-page rule:
    #   tier 0 — ListenBrainz knows the track (its recordings' listen
    #            counts summed — a track binds to every recording of
    #            the song); order by listens * relevance descending
    #   tier 1 — ListenBrainz knows nothing but the user has played it
    #            locally; order by play_count * relevance
    # Tracks with no popularity signal at all fall out — keeps the
    # block honest on a freshly-imported library.
    #
    # Tier ordering, weighting and the 5-row cap all happen in SQL.
    # `candidates` holds one row per track: the copy the ACTIVE output
    # opens natively (param hqp_id — a local rip plays by
    # its file, a copy held at the HQPlayer by track uuid, `location`),
    # while the tag is read over EVERY copy of the track (a song on an
    # album and on a best-of is one track — the copy that plays is picked
    # for the output, not for the tag); the outer SELECT applies the
    # two-tier order and LIMITs to top 5, so we never haul tens of
    # thousands of rows into Python for a genre with a large catalogue.
    from scanner import gone_prefixes
    hqp_id = active_hqp_endpoint()
    genre["popular_tracks"] = db_query(f"""
        WITH g AS (
            SELECT id, name_key FROM genres WHERE id = %(id)s::uuid
        ),
        artist_weights AS (
            SELECT at.artist_id, MAX(at.weight)::int AS weight
            FROM tags tg
            JOIN artist_tags at ON at.tag_id = tg.id
            WHERE tg.name_key = (SELECT name_key FROM g)
            GROUP BY at.artist_id
        ),
        copies AS (
            SELECT mf.id, mf.track_id, mf.duration_seconds,
                   mf.is_lossless, mf.sample_rate, mf.bit_depth,
                   av.location, av.hqp_endpoint_id, {HERE} AS here, av.album_id
            FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
            UNION ALL
            SELECT hf.id, hf.track_id, hf.duration_seconds,
                   hf.is_lossless, hf.sample_rate, hf.bit_depth,
                   av.location, av.hqp_endpoint_id, true, av.album_id
            FROM hqp_library_files hf JOIN album_variants av ON av.id = hf.album_variant_id
        ),
        -- Driven from the copies (a tagged phantom artist's discography is
        -- in track_artists: walked from the weighted artists it read 620 k
        -- rows for Electronic on the master's copy)
        copy_primary AS MATERIALIZED (
            SELECT f.track_id, ta.artist_id FROM copies f
            JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
        ),
        -- The tracks whose relevance is above 0: a copy on an album of the
        -- genre, or a primary artist the genre's tag weighs. Every row of such
        -- a track is kept below (the tag is read over all its copies); the
        -- rest of the library would only be dropped there, after its
        -- popularity was summed.
        relevant AS (
            SELECT f.track_id FROM copies f
            JOIN album_genres ag ON ag.album_id = f.album_id AND ag.genre_id = (SELECT id FROM g)
            UNION
            SELECT cp.track_id FROM copy_primary cp
            JOIN artist_weights aw ON aw.artist_id = cp.artist_id AND aw.weight > 0
        ),
        track_pop AS (
            SELECT tm.track_id, SUM(lr.listen_count) AS listens
            FROM relevant r
            JOIN track_mbids tm ON tm.track_id = r.track_id
            JOIN lb_recording lr ON lr.recording_mbid = tm.recording_mbid
            GROUP BY tm.track_id
        ),
        candidates AS (
            SELECT DISTINCT ON (t.id)
                   t.id::text AS track_id,
                   CASE WHEN f.location = 'local' THEN f.id END AS media_file_id,
                   f.location::text AS location,
                   t.title,
                   al.title AS album,
                   a.name AS artist,
                   f.duration_seconds AS duration,
                   GREATEST(
                       CASE WHEN bool_or(ag.album_id IS NOT NULL) OVER (PARTITION BY t.id)
                            THEN 100 ELSE 0 END,
                       COALESCE(aw.weight, 0)
                   )::int AS relevance_pct,
                   COALESCE(lps.play_count, 0)::int AS local_plays,
                   COALESCE(tp.listens, 0)::bigint AS lb_listens
            FROM relevant r
            JOIN tracks t ON t.id = r.track_id
            JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
            JOIN artists a ON a.id = ta.artist_id
            JOIN copies f ON f.track_id = t.id
            JOIN albums al ON al.id = f.album_id
            LEFT JOIN album_genres ag
                   ON ag.album_id = f.album_id AND ag.genre_id = (SELECT id FROM g)
            LEFT JOIN artist_weights aw ON aw.artist_id = ta.artist_id
            LEFT JOIN local_play_stats lps ON lps.track_id = t.id
            LEFT JOIN track_pop tp ON tp.track_id = t.id
            ORDER BY t.id, {owned_rank('f')}, {best_rip_order('f')}
        )
        SELECT track_id, media_file_id, location, title, album, artist, duration,
               lb_listens > 0 AS from_listenbrainz
        FROM candidates
        WHERE relevance_pct > 0 AND (lb_listens > 0 OR local_plays > 0)
        ORDER BY
            CASE WHEN lb_listens > 0 THEN 0 ELSE 1 END,
            lb_listens * relevance_pct DESC,
            local_plays * relevance_pct DESC,
            title, track_id
        LIMIT 5
    """, {"id": genre_id, "hqp_id": hqp_id, "gone": gone_prefixes()})
    # The credit line names ListenBrainz only where its numbers actually
    # ranked something on this page.
    genre["listenbrainz_used"] = any(t.pop("from_listenbrainz", False)
                                     for t in genre["popular_tracks"])

    return genre


@router.get("/{genre_id}/artists")
def get_genre_artists(genre_id: str, offset: int = Query(ARTISTS_SHOWN, ge=0)) -> dict:
    """The genre's artists past the page's first ARTISTS_SHOWN, all of them:
    the grid's "See all"."""
    return _cohort(genre_id, None, offset)
