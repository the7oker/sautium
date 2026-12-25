"""Genre materialization — folded into the canon layer.

MB release-group tags that are real genres → `album_genres(source='mb')`.
`refresh_album_mb_genres` is the full idempotent rebuild (used on dump reload);
`materialize_album_genres` is the targeted variant, for the albums whose group
was just written: the phantoms a discography sync mints, the owned albums a
canon pass gives a group (`materialize_artists_genres`, `distill_album_residue`)
— each has its genres with its group, not at the next dump reload.
"""
import logging
from typing import Callable, Dict, Iterable, List

logger = logging.getLogger(__name__)

ProgressCb = Callable[[dict], None]


def _noop(_evt: dict) -> None:
    pass


def refresh_album_mb_genres(progress_cb: ProgressCb = _noop) -> int:
    """(Re)build album_genres(source='mb') from MusicBrainz release-group tags that
    are real genres (tag.name ∈ the curated genre vocabulary), for every album
    carrying a release-group MBID (albums.musicbrainz_id). count = MB community
    vote count. Genre entities are minted via the same genre_uuid/normalize path
    as file tags, so 'mb' and 'filetag' rows dedupe by genre_id in readers.
    A group the AI canon gave ('ai') is a judgment nothing derives from: its
    album takes none. Idempotent: replaces the whole 'mb' source in one
    transaction."""
    from psycopg2.extras import execute_values
    from db_pool import get_conn
    from uuid_utils import genre_uuid
    from normalize_genres import normalize_genre_name

    with get_conn() as conn:
        try:
            conn.autocommit = False
            with conn.cursor() as cur:
                # MB genre vocabulary (~2k) → our normalized genre entities. Only
                # the name→uuid step needs Python; the per-album rollup is in SQL.
                cur.execute("SELECT name FROM mb_genre WHERE name IS NOT NULL")
                tag_lc_to_gid: Dict[str, str] = {}
                genres: Dict[str, str] = {}
                for (name,) in cur.fetchall():
                    norm = normalize_genre_name(name)
                    gid = str(genre_uuid(norm))   # execute_values wants text, not uuid.UUID
                    tag_lc_to_gid[name.lower()] = gid
                    genres[gid] = norm
                if not tag_lc_to_gid:
                    logger.warning("mb_genre empty — skipping album mb-genre refresh")
                    conn.rollback()
                    return 0

                execute_values(cur,
                    "INSERT INTO genres (id, name) VALUES %s ON CONFLICT (id) DO NOTHING",
                    list(genres.items()))

                cur.execute("CREATE TEMP TABLE _mbg (tag_lc text PRIMARY KEY, "
                            "genre_id uuid NOT NULL) ON COMMIT DROP")
                execute_values(cur, "INSERT INTO _mbg (tag_lc, genre_id) VALUES %s",
                               list(tag_lc_to_gid.items()))

                cur.execute("DELETE FROM album_genres WHERE source = 'mb'")
                cur.execute("""
                    INSERT INTO album_genres (album_id, genre_id, source, count)
                    SELECT al.id, m.genre_id, 'mb', MAX(rgt.count)
                    FROM albums al
                    JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
                    JOIN mb_release_group_tag rgt
                      ON rgt.release_group = rg.id AND rgt.count > 0
                    JOIN mb_tag mt ON mt.id = rgt.tag
                    JOIN _mbg m ON m.tag_lc = lower(mt.name)
                    WHERE al.musicbrainz_id IS NOT NULL
                      AND al.mb_match_confidence IS DISTINCT FROM 'ai'
                    GROUP BY al.id, m.genre_id
                    ON CONFLICT (album_id, genre_id, source)
                    DO UPDATE SET count = EXCLUDED.count
                """)
                n = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    logger.info("refreshed album_genres(mb): %d rows", n)
    progress_cb({"phase": "mb_genres", "count": n})
    return n


def materialize_album_genres(album_ids: List[str]) -> int:
    """Targeted album_genres(source='mb') materialization for a specific set of
    albums (e.g. phantom albums just minted by a discography sync): what
    refresh_album_mb_genres would leave them with, where their group's row is
    here. A genre of the group an album held before goes — but not off a row
    another author gave, whose genres are his. Idempotent: writes what changed,
    safe to call per batch. Returns the rows written."""
    if not album_ids:
        return 0
    from psycopg2.extras import execute_values
    from db_pool import get_conn
    from uuid_utils import genre_uuid
    from normalize_genres import normalize_genre_name

    ids = [str(a) for a in album_ids]
    with get_conn() as conn:
        try:
            conn.autocommit = False
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM mb_genre WHERE name IS NOT NULL")
                tag_lc_to_gid: Dict[str, str] = {}
                genres: Dict[str, str] = {}
                for (name,) in cur.fetchall():
                    norm = normalize_genre_name(name)
                    gid = str(genre_uuid(norm))
                    tag_lc_to_gid[name.lower()] = gid
                    genres[gid] = norm
                if not tag_lc_to_gid:
                    conn.rollback()
                    return 0

                execute_values(cur,
                    "INSERT INTO genres (id, name) VALUES %s ON CONFLICT (id) DO NOTHING",
                    list(genres.items()))

                cur.execute("CREATE TEMP TABLE _mbg (tag_lc text PRIMARY KEY, "
                            "genre_id uuid NOT NULL) ON COMMIT DROP")
                execute_values(cur, "INSERT INTO _mbg (tag_lc, genre_id) VALUES %s",
                               list(tag_lc_to_gid.items()))

                cur.execute("""
                    WITH al AS MATERIALIZED (
                        SELECT a.id, a.imported, rg.id AS rg
                          FROM albums a JOIN mb_release_group rg ON rg.gid = a.musicbrainz_id
                         WHERE a.id = ANY(%(ids)s::uuid[]) AND a.mb_match_confidence IS DISTINCT FROM 'ai'),
                    held AS MATERIALIZED (
                        SELECT al.id AS album_id, m.genre_id, MAX(rgt.count) AS count
                          FROM al
                          JOIN mb_release_group_tag rgt ON rgt.release_group = al.rg AND rgt.count > 0
                          JOIN mb_tag mt ON mt.id = rgt.tag
                          JOIN _mbg m ON m.tag_lc = lower(mt.name)
                         GROUP BY al.id, m.genre_id),
                    gone AS (
                        DELETE FROM album_genres ag USING al
                         WHERE ag.album_id = al.id AND ag.source = 'mb' AND NOT al.imported
                           AND NOT EXISTS (SELECT 1 FROM held h
                                            WHERE h.album_id = ag.album_id AND h.genre_id = ag.genre_id))
                    INSERT INTO album_genres (album_id, genre_id, source, count)
                    SELECT album_id, genre_id, 'mb', count FROM held
                    ON CONFLICT (album_id, genre_id, source) DO UPDATE SET count = EXCLUDED.count
                     WHERE album_genres.count IS DISTINCT FROM EXCLUDED.count
                """, {"ids": ids})
                n = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    return n


def materialize_artists_genres(artist_ids: Iterable[str]) -> int:
    """materialize_album_genres for every owned album of these artists that
    holds a group: a canon pass runs it over each batch behind the editions, the
    last to write a group in it, whichever tier did."""
    from db_pool import db_query
    return materialize_album_genres([r["id"] for r in db_query("""
        SELECT DISTINCT a.id::text AS id FROM albums a
          JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary'
         WHERE aa.artist_id = ANY(%(ids)s::uuid[]) AND a.musicbrainz_id IS NOT NULL
           AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id)""", {"ids": list(artist_ids)})])
