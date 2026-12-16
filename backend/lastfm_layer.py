"""The node's own copy of Last.fm, held to a cap (LASTFM-WORKER-2 Part B).

The Worker keeps the network's answers 50 MB at most and 30 days at most
(worker/lastfm.js). A node's own layer — the bios' text, the tags, the
similars, the genres' texts (artist_bios, artist_tags, similar_artists,
genre_descriptions, source 'lastfm'), counted as the UTF-8 bytes of what
Last.fm said — follows the same clock and a cap of its own, written here as
the Worker's is: the visible proof of intent (LASTFM-EXIT-1, the owner's word
of 2026-12-15).

What stays: the top set's layer, refreshed on its due (the background's step,
sql_queries.ARTIST_LASTFM_EXPIRED); the layer of every artist the node
engages with (sql_queries.ARTIST_ENGAGED_SET), and the text of every genre an
owned album carries; a page a person opened, 30 days from that day; an answer
until the Worker's word on it (its expires_at).

What goes, at each background pass (`keep_to_cap`, "the Last.fm layer's cap",
the step the owner's yes on this slice's numbers named): the layer of an
artist no one here engages with, whose page no one opened within 30 days and
every part of which is past the Worker's word; the text of a genre likewise.
Then, while what is left exceeds the cap, whole items from the bottom of the
node's own rank (`_EVICT`). A page opened later asks again — often a Worker
hit, free to the node's share.

What stays when its text goes: the values derived from it — the bio's and the
genre's vectors (artist_bio_embeddings, genre_desc_embeddings, kept with the
digest of their text, so a text that returns unchanged is not embedded
again), a track's vector made with the artist's tags
(text_embeddings.lastfm_tags), `artists.bio_gender` and `is_vocalist`. Local
only, used to find, never to train (the terms' 4.3.5), and each marked as
Last.fm's by its table or its column, so that 9.3's deletion is one step:
`forget_all`, written and never run by the node itself (python -m
lastfm_layer forget --confirm).
"""

import argparse
import logging
import sys
from typing import Callable, Dict

from sqlalchemy import text
from sqlalchemy.orm import Session

from sql_queries import ARTIST_ENGAGED_SET, LASTFM_TOP_DAYS, LASTFM_TOP_SET, VARIOUS_ARTISTS_MBID

logger = logging.getLogger(__name__)

# The node's cap, as the Worker's (CACHE_CAP_BYTES): the layer's UTF-8 bytes
LAYER_CAP_BYTES = 50_000_000
# How long a page a person opened keeps what it shows
OPENED_KEEPS = "30 days"

# What Last.fm said of an artist, in bytes: the bio's texts, its page and its
# two counts as digits; each tag's name and weight; each similar's name and
# match. One row an artist that holds any of it.
_ARTIST_BYTES = """
    SELECT l.artist_id,
           coalesce((SELECT octet_length(coalesce(ab.summary, '')) + octet_length(coalesce(ab.content, ''))
                            + octet_length(coalesce(ab.url, '')) + length(coalesce(ab.listeners::text, ''))
                            + length(coalesce(ab.playcount::text, ''))
                       FROM artist_bios ab WHERE ab.artist_id = l.artist_id AND ab.source = 'lastfm'), 0)
         + coalesce((SELECT sum(octet_length(t.name) + length(x.weight::text))
                       FROM artist_tags x JOIN tags t ON t.id = x.tag_id
                      WHERE x.artist_id = l.artist_id AND x.source = 'lastfm'), 0)
         + coalesce((SELECT sum(octet_length(s.name) + length(y.match_score::text))
                       FROM similar_artists y JOIN artists s ON s.id = y.similar_artist_id
                      WHERE y.artist_id = l.artist_id AND y.source = 'lastfm'), 0) AS bytes
      FROM (SELECT artist_id FROM artist_bios WHERE source = 'lastfm'
            UNION SELECT artist_id FROM artist_tags WHERE source = 'lastfm'
            UNION SELECT artist_id FROM similar_artists WHERE source = 'lastfm') l"""

_GENRE_BYTES = """
    SELECT gd.genre_id,
           octet_length(coalesce(gd.summary, '')) + octet_length(coalesce(gd.content, ''))
           + octet_length(coalesce(gd.url, '')) AS bytes
      FROM genre_descriptions gd WHERE gd.source = 'lastfm'"""

# A genre an owned album carries (genre is album-grain)
_GENRE_ENGAGED = """EXISTS (SELECT 1 FROM album_genres ag
                     JOIN album_variants av ON av.album_id = ag.album_id
                     JOIN owned_files f ON f.album_variant_id = av.id
                    WHERE ag.genre_id = gd.genre_id)"""

# The artists whose layer goes: none here engages him, no page opened him
# within OPENED_KEEPS, and every part is past the Worker's word (a part never
# asked has no clock to wait for; similars stored before his bio row are
# kept from their answer, sql_queries.ARTIST_SIMILAR_EXPIRED)
_ARTISTS_GONE = f"""
    SELECT l.artist_id
      FROM (SELECT artist_id FROM artist_bios WHERE source = 'lastfm'
            UNION SELECT artist_id FROM artist_tags WHERE source = 'lastfm'
            UNION SELECT artist_id FROM similar_artists WHERE source = 'lastfm') l
      JOIN artists a ON a.id = l.artist_id
      LEFT JOIN artist_bios ab ON ab.artist_id = l.artist_id AND ab.source = 'lastfm'
     WHERE (ab.opened_at IS NULL OR ab.opened_at <= now() - INTERVAL '{OPENED_KEEPS}')
       AND greatest(coalesce(ab.info_expires_at, '-infinity'), coalesce(ab.tags_expires_at, '-infinity'),
                    coalesce(ab.similar_expires_at, a.last_similar_sync + INTERVAL '{OPENED_KEEPS}',
                             '-infinity')) <= now()
       AND l.artist_id NOT IN ({ARTIST_ENGAGED_SET})"""

_GENRES_GONE = f"""
    SELECT gd.genre_id FROM genre_descriptions gd
     WHERE gd.source = 'lastfm'
       AND (gd.opened_at IS NULL OR gd.opened_at <= now() - INTERVAL '{OPENED_KEEPS}')
       AND coalesce(gd.expires_at, '-infinity') <= now()
       AND NOT {_GENRE_ENGAGED}"""

# Under the cap, what is kept first: the top set by its rank
# (sql_queries.LASTFM_TOP_SET), then the pages opened within OPENED_KEEPS (the
# newest first), then the genres owned albums carry, then the other engaged
# artists in the top set's own order (the listening of LASTFM_TOP_DAYS, then
# the owned duration), then the rest (the row stored or touched last first). Whatever runs
# past the cap goes, from the bottom.
_EVICT = f"""
    WITH top AS ({LASTFM_TOP_SET}
    ), listened AS (
        SELECT ta.artist_id, sum(lh.duration_listened) AS secs
          FROM listening_history lh
          JOIN track_artists ta ON ta.track_id = lh.track_id AND ta.role = 'primary'
         WHERE lh.completed AND NOT lh.skipped
           AND lh.started_at > now() - INTERVAL '{LASTFM_TOP_DAYS} days'
         GROUP BY ta.artist_id
    ), owned AS (
        SELECT ta.artist_id, sum(o.secs) AS secs
          FROM (SELECT DISTINCT ON (f.track_id) f.track_id, f.duration_seconds AS secs
                  FROM owned_files f ORDER BY f.track_id) o
          JOIN track_artists ta ON ta.track_id = o.track_id AND ta.role = 'primary'
         GROUP BY ta.artist_id
    ), engaged AS ({ARTIST_ENGAGED_SET}
    ), items AS (
        SELECT 'artist' AS kind, b.artist_id AS id, b.bytes,
               CASE WHEN tp.rank IS NOT NULL THEN 0
                    WHEN ab.opened_at > now() - INTERVAL '{OPENED_KEEPS}' THEN 1
                    WHEN e.artist_id IS NOT NULL THEN 3
                    ELSE 4 END AS tier,
               CASE WHEN tp.rank IS NOT NULL THEN -tp.rank
                    WHEN ab.opened_at > now() - INTERVAL '{OPENED_KEEPS}' THEN extract(epoch FROM ab.opened_at)
                    ELSE coalesce(l.secs, 0) END AS k1,
               coalesce(o.secs, 0) AS k2,
               coalesce(extract(epoch FROM ab.updated_at), 0) AS k3
          FROM ({_ARTIST_BYTES}) b
          LEFT JOIN artist_bios ab ON ab.artist_id = b.artist_id AND ab.source = 'lastfm'
          LEFT JOIN top tp ON tp.artist_id = b.artist_id
          LEFT JOIN (SELECT DISTINCT artist_id FROM engaged) e ON e.artist_id = b.artist_id
          LEFT JOIN listened l ON l.artist_id = b.artist_id
          LEFT JOIN owned o ON o.artist_id = b.artist_id
         WHERE b.artist_id NOT IN (SELECT artist_id FROM artist_mbids
                                    WHERE mbid = '{VARIOUS_ARTISTS_MBID}'::uuid)
        UNION ALL
        SELECT 'genre', g.genre_id, g.bytes,
               CASE WHEN gd.opened_at > now() - INTERVAL '{OPENED_KEEPS}' THEN 1
                    WHEN {_GENRE_ENGAGED} THEN 2 ELSE 4 END,
               coalesce(extract(epoch FROM gd.opened_at), 0), 0,
               coalesce(extract(epoch FROM gd.updated_at), 0)
          FROM ({_GENRE_BYTES}) g
          JOIN genre_descriptions gd ON gd.genre_id = g.genre_id AND gd.source = 'lastfm'
    ), ranked AS (
        SELECT kind, id,
               sum(bytes) OVER (ORDER BY tier, k1 DESC, k2 DESC, k3 DESC, kind, id
                                ROWS UNBOUNDED PRECEDING) AS running
          FROM items
    )
    SELECT kind, id::text AS id FROM ranked WHERE running > :cap"""


# The digest of a bio's (artist_bios `ab`) or a genre's (genre_descriptions
# `gd`) stored text, kept on the vectors made from it (text_md5): a text is
# embedded again only when it changed. The layer's cap removes the text of an
# artist no one engages with and keeps his vectors (LASTFM-WORKER-2); a page
# that brings the same text back finds them its own and costs no forward.
# A vector made before the digest was kept (121) holds none, and reads as made
# from the text stored now: whatever replaces or removes that text pins the
# digest first (pin_bio_digests, pin_genre_digests), so a different text that
# comes later is embedded, and the same one is not.
BIO_MD5 = "md5(coalesce(ab.summary, '') || E'\\n' || coalesce(ab.content, ''))::uuid"
GENRE_MD5 = "md5(coalesce(gd.summary, '') || E'\\n' || coalesce(gd.content, ''))::uuid"


def pin_bio_digests(db: Session, artist_ids: list) -> None:
    """Before an artist's stored bio is replaced or removed: his vectors that
    hold no digest take the one of the text they were made from, the one
    stored now."""
    if artist_ids:
        db.execute(text(f"""
            UPDATE artist_bio_embeddings e SET text_md5 = {BIO_MD5}
              FROM artist_bios ab
             WHERE ab.artist_id = e.artist_id AND ab.source = 'lastfm' AND e.text_md5 IS NULL
               AND (ab.summary IS NOT NULL OR ab.content IS NOT NULL)
               AND e.artist_id = ANY(CAST(:ids AS uuid[]))"""), {"ids": [str(i) for i in artist_ids]})


def pin_genre_digests(db: Session, genre_ids: list) -> None:
    """As pin_bio_digests, for a genre's text."""
    if genre_ids:
        db.execute(text(f"""
            UPDATE genre_desc_embeddings e SET text_md5 = {GENRE_MD5}
              FROM genre_descriptions gd
             WHERE gd.genre_id = e.genre_id AND gd.source = 'lastfm' AND e.text_md5 IS NULL
               AND e.genre_id = ANY(CAST(:ids AS uuid[]))"""), {"ids": [str(i) for i in genre_ids]})


def layer_bytes(db: Session) -> int:
    """The node's Last.fm layer, in UTF-8 bytes (the module's count)."""
    return int(db.execute(text(f"SELECT coalesce((SELECT sum(bytes) FROM ({_ARTIST_BYTES}) a), 0) "
                               f"+ coalesce((SELECT sum(bytes) FROM ({_GENRE_BYTES}) g), 0)")).scalar())


def _drop_artists(db: Session, ids: list) -> None:
    """An artist's layer, whole: his bio row (with its clocks), his tags, his
    similars and the marks they leave. A page that opens him asks again."""
    if not ids:
        return
    params = {"ids": ids}
    pin_bio_digests(db, ids)
    db.execute(text("DELETE FROM artist_tags WHERE source = 'lastfm' AND artist_id = ANY(CAST(:ids AS uuid[]))"),
               params)
    db.execute(text("DELETE FROM similar_artists WHERE source = 'lastfm' "
                    "AND artist_id = ANY(CAST(:ids AS uuid[]))"), params)
    # His similars were never answered, as far as a page or the top set reads it
    db.execute(text("UPDATE artists SET last_similar_sync = NULL WHERE id = ANY(CAST(:ids AS uuid[]))"), params)
    # The bio-only mark (the full set owed) of a layer that is no longer here
    db.execute(text("DELETE FROM external_metadata WHERE entity_type = 'artist' AND source = 'lastfm' "
                    "AND metadata_type = 'info' AND entity_id = ANY(CAST(:ids AS text[]))"), params)
    db.execute(text("DELETE FROM artist_bios WHERE source = 'lastfm' AND artist_id = ANY(CAST(:ids AS uuid[]))"),
               params)


def _drop_genres(db: Session, ids: list) -> None:
    if ids:
        pin_genre_digests(db, ids)
        db.execute(text("DELETE FROM genre_descriptions WHERE source = 'lastfm' "
                        "AND genre_id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})


# Vectors pinned in one transaction: a pin rewrites a vector row (each index
# takes it again, the HNSW graph too), ~2 ms a row on the reference rig
_PIN_BATCH = 1000


def keep_to_cap(db: Session, cap: int = LAYER_CAP_BYTES,
                stop: Callable[[], bool] = lambda: False) -> Dict[str, int]:
    """The Last.fm layer's cap (the module's docstring): what goes by the
    selection, then what runs past the cap, in one transaction. Before it,
    the vectors of the artists going that hold no digest yet (made before
    121) take theirs, a batch a transaction, `stop` asked between two: a
    pass it ends removes nothing, and the next finds them pinned. Idempotent:
    a second run finds nothing to remove. Returns {artists, genres, evicted,
    bytes}: the artists' and the genres' layers removed by the selection,
    the items the cap evicted, and the layer's bytes after."""
    artists = [str(r[0]) for r in db.execute(text(_ARTISTS_GONE))]
    db.commit()
    for at in range(0, len(artists), _PIN_BATCH):
        if stop():
            return {"artists": 0, "genres": 0, "evicted": 0, "bytes": layer_bytes(db)}
        pin_bio_digests(db, artists[at:at + _PIN_BATCH])
        db.commit()
    artists = [str(r[0]) for r in db.execute(text(_ARTISTS_GONE))]
    genres = [str(r[0]) for r in db.execute(text(_GENRES_GONE))]
    _drop_artists(db, artists)
    _drop_genres(db, genres)
    size = layer_bytes(db)
    evicted = []
    if size > cap:      # the rank reads the whole layer: only when there is something to cut
        evicted = db.execute(text(_EVICT), {"cap": cap}).fetchall()
        _drop_artists(db, [r.id for r in evicted if r.kind == "artist"])
        _drop_genres(db, [r.id for r in evicted if r.kind == "genre"])
        size = layer_bytes(db)
    db.commit()
    if artists or genres or evicted:
        logger.info("Last.fm layer: %d artists' and %d genres' copies past their 30 days removed, "
                    "%d evicted under the cap; %.1f MB kept", len(artists), len(genres), len(evicted),
                    size / 1e6)
    return {"artists": len(artists), "genres": len(genres), "evicted": len(evicted), "bytes": size}


def forget_all(db: Session) -> Dict[str, int]:
    """Last.fm's 9.3: on suspension or termination, every Last.fm Data and
    any data derived from it, deleted — written here as one step, run only
    by a person (the CLI below), never by the node itself.

    Deleted: every Last.fm row (bios, tags, similars, genres' texts, its
    verdicts and marks in external_metadata, the MBID Last.fm gave a name);
    the vectors of the bios and the genres' texts (their tables are Last.fm's
    alone); a track's vector made with its artist's tags, or before that was
    marked (text_embeddings.lastfm_tags not false), which the background
    embeds again from the rest of its text; the gender read off the bio (`bio_gender`, the
    shown gender derived again from MusicBrainz's and a carried word alone,
    apply_mb_artist_facts); `is_vocalist`, whose one source is Last.fm's bio
    (a seed's values were its exporter's reading of the same) — unknown
    again. The person's own imported Last.fm history (his listens) is not
    touched: his data, not Last.fm's catalogue — the owner's call."""
    out: Dict[str, int] = {}
    for name, sql in (
        ("artist_tags", "DELETE FROM artist_tags WHERE source = 'lastfm'"),
        ("similar_artists", "DELETE FROM similar_artists WHERE source = 'lastfm'"),
        ("artist_bios", "DELETE FROM artist_bios WHERE source = 'lastfm'"),
        ("genre_descriptions", "DELETE FROM genre_descriptions WHERE source = 'lastfm'"),
        ("external_metadata", "DELETE FROM external_metadata WHERE source = 'lastfm'"),
        ("artist_bio_embeddings", "DELETE FROM artist_bio_embeddings"),
        ("genre_desc_embeddings", "DELETE FROM genre_desc_embeddings"),
        ("text_embeddings", "DELETE FROM text_embeddings WHERE lastfm_tags IS NOT FALSE"),
        ("last_similar_sync", "UPDATE artists SET last_similar_sync = NULL WHERE last_similar_sync IS NOT NULL"),
        ("lastfm_mbid", "UPDATE artists SET lastfm_mbid = NULL WHERE lastfm_mbid IS NOT NULL"),
        ("is_vocalist", "UPDATE artists SET is_vocalist = 'unknown' WHERE is_vocalist <> 'unknown'"),
    ):
        out[name] = db.execute(text(sql)).rowcount
    read = [r[0] for r in db.execute(text(
        "UPDATE artists SET bio_gender = NULL WHERE bio_gender IS NOT NULL RETURNING id"))]
    out["bio_gender"] = len(read)
    out["gender"] = db.execute(text("SELECT apply_mb_artist_facts(CAST(:ids AS uuid[]))"),
                               {"ids": [str(i) for i in read]}).scalar() if read else 0
    db.commit()
    logger.warning("Last.fm's data and what was derived from it deleted: %s", out)
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lastfm_layer",
                                     description="The node's Last.fm layer: its size, or 9.3's deletion.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("size", help="the layer's bytes against its cap")
    forget = sub.add_parser("forget", help="delete every Last.fm Data and what was derived from it (9.3)")
    forget.add_argument("--confirm", action="store_true", help="required: the deletion cannot be undone")
    args = parser.parse_args(argv)
    from database import get_db_context
    with get_db_context() as db:
        if args.command == "size":
            print(f"{layer_bytes(db) / 1e6:.2f} MB of {LAYER_CAP_BYTES / 1e6:.0f} MB")
            return 0
        if not args.confirm:
            print("Nothing deleted: add --confirm to delete every Last.fm Data and what was derived from it.")
            return 2
        print(forget_all(db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
