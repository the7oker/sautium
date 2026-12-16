"""
Text embedding generation using sentence-transformers.
Generates 1024-dimensional text embeddings from track metadata for semantic search.

Operates on tracks (one embedding per track). Uses track_artists, album_genres,
and enrichment data (artist_bios, tags) to compose descriptive text.
"""

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

from config import settings
from database import get_db_context
from models import EmbeddingModel
from uuid_utils import embedding_model_uuid

logger = logging.getLogger(__name__)


def coverage_of(db: Session, pending, params: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """What a text step embedded and what it would take next, counted by the
    step's own pick, `pending(force)` (its SELECT, no order, no limit): the
    rows it would take forced are its whole set, those it takes unforced are
    the waiting ones (This machine's Background work, BG-ROWS-1)."""
    row = db.execute(sa_text(f"SELECT (SELECT count(*) FROM ({pending(True)}) every_row) AS total, "
                             f"(SELECT count(*) FROM ({pending(False)}) owed) AS waiting"),
                     params or {}).one()
    return {"embedded": row.total - row.waiting, "waiting": row.waiting}


def pending_sql(force: bool = False, filtered: bool = False) -> str:
    """The tracks this step embeds, one row each: owned — phantom tracklist
    rows (no owned file) have no genre/feature context and must not occupy
    the GPU batch; a track held at an HQPlayer is owned, the text is
    metadata and needs no bytes — and, unless `force`, with no vector yet;
    `filtered`, those of :filter_track_ids alone.

    Driven FROM owned_files — the owned set — never from tracks, the same
    rule the lyrics planner already carries. tracks now holds millions of
    trackless phantom rows, so asking it for the owned ~37k walked all of
    them: 3.4 s per batch against 16 ms (measured). The background loop
    drains this queue, and pays it every pass. GROUP BY collapses the
    several files a track can own (CUE slices, duplicate rips, a copy at
    the HQPlayer) back to one row per track."""
    where = []
    if not force:
        where.append("NOT EXISTS (SELECT 1 FROM text_embeddings te WHERE te.track_id = mf.track_id)")
    if filtered:
        where.append("mf.track_id = ANY(:filter_track_ids)")
    where_clause = ("WHERE " + " AND ".join(where)) if where else ""
    return f"SELECT mf.track_id FROM owned_files mf {where_clause} GROUP BY mf.track_id"


def coverage(db: Session) -> Dict[str, int]:
    """Owned tracks with their metadata's vector, and those waiting for it."""
    return coverage_of(db, pending_sql)


# The line of a track's text that carries its artist's tags — Last.fm's
# (artist_tags): a vector of such a text is marked derived from Last.fm
# (text_embeddings.lastfm_tags), for 9.3's step (lastfm_layer.forget_all)
ARTIST_STYLE = "Artist style: "


def save_vectors(db: Session, table: str, owner: str, owners: str, model_id,
                 rows: List[Tuple[Any, Optional[int], np.ndarray]],
                 fixed: Optional[Dict[str, int]] = None,
                 each: Optional[Dict[str, Tuple[str, list]]] = None) -> List[str]:
    """Write one batch of the text model's vectors into `table` — `rows` are
    (owner id, chunk index, vector), the chunk None for a table of
    one vector an owner (text_embeddings) — in one statement that takes each
    owner's row of `owners` FOR KEY SHARE: an owner the canon merged or removed
    while the batch was encoded is not there to take and is skipped, and none
    taken can go before this transaction ends. An owner that holds a vector
    of the model already (written meanwhile, or moved to it by a merge — of
    another text, for a table of chunks) is skipped whole and keeps what it
    holds. Returns the owner of every row written, as text: an owner once a
    chunk.

    Every writer of the model's vectors writes so — the tracks' texts and
    lyrics, the artists' bios, the genres' descriptions: until 2026-12-01
    each flushed row by row, and one owner merged under a batch failed the
    flush and the session with it — the rest of the batch was lost, or rolled
    back while counted written (MASTER-PI F23, NODE-FIXES-2 B-210). `fixed`
    names columns every row of the batch takes the same value of, `each`
    columns of a value per row ({column: (its SQL array type, the values)}).
    No chunk's text is kept: a bio's or a genre's is Last.fm's
    (LASTFM-WORKER-2)."""
    if not rows:
        return []
    params = {"model": str(model_id),
              "owners": [str(r[0]) for r in rows],
              "vectors": ["[" + ",".join(str(float(x)) for x in r[2]) + "]" for r in rows]}
    per_row = {"chunk_index": ("int[]", [r[1] for r in rows])} if rows[0][1] is not None else {}
    per_row.update(each or {})
    columns, source, arrays = "", "", ""
    for column, (array_type, values) in per_row.items():
        columns += f", {column}"
        source += f", r.{column}"
        arrays += f", CAST(:each_{column} AS {array_type})"
        params[f"each_{column}"] = values
    names = columns
    for column, value in (fixed or {}).items():
        columns += f", {column}"
        source += f", :fixed_{column}"
        params[f"fixed_{column}"] = value
    written = db.execute(sa_text(f"""
        INSERT INTO {table} ({owner}, model_id, vector{columns})
        SELECT r.owner, CAST(:model AS uuid), CAST(r.vector AS vector){source}
          FROM unnest(CAST(:owners AS uuid[]), CAST(:vectors AS text[]){arrays})
               AS r(owner, vector{names})
         WHERE r.owner IN (SELECT id FROM {owners}
                            WHERE id = ANY(CAST(:owners AS uuid[])) FOR KEY SHARE)
           AND NOT EXISTS (SELECT 1 FROM {table} x
                            WHERE x.{owner} = r.owner AND x.model_id = CAST(:model AS uuid))
        ON CONFLICT DO NOTHING
        RETURNING {owner}::text"""), params).fetchall()
    return [w[0] for w in written]


class TextEmbeddingGenerator:
    """Generate text embeddings from track metadata using sentence-transformers."""

    def __init__(
        self,
        model_name: Optional[str] = None,
        batch_size: Optional[int] = None,
        device: Optional[str] = None,
    ):
        self.model_name = model_name or settings.text_embedding_model
        self.batch_size = batch_size or settings.text_embedding_batch_size
        self.dimension = settings.text_embedding_dimension

        from device import get_device
        self.device = device or get_device()

    # Read from the module's cache at each use, never kept here: that cache
    # is the encoder's one owner, which model_cache's give-back empties
    # (MODELS-RUN-1, B-195)
    def load_model(self):
        """The process-wide text encoder, loaded if it is not."""
        import model_cache
        get_text_embedder = model_cache.model_module("text_embedder").get_text_embedder
        return get_text_embedder(self.model_name, self.device)

    @property
    def model(self):
        return self.load_model()

    def encode(self, texts: List[str]) -> Tuple[List[Optional[np.ndarray]], Set[int]]:
        """
        Encode a list of texts into embeddings.

        Args:
            texts: List of text strings.

        Returns:
            a 1024-d vector per text, None for one the device could not
            take, and the indices of those (text_embedder.encode).
        """
        from text_embedder import encode
        return encode(self.model, texts, batch_size=self.batch_size, device=self.device)

    def compose_tracks_text_batch(
        self, db: Session, track_ids: list
    ) -> Dict:
        """
        Build descriptive text for multiple tracks in a single efficient query.

        Returns dict mapping track_id -> composed text string.
        """
        if not track_ids:
            return {}

        # NOTE: artist bios and genre descriptions are embedded apart, chunked
        # (artist_bio_embeddings, genre_desc_embeddings: enrichment_embeddings),
        # never in this text.
        query = sa_text("""
            SELECT
                t.id as track_id,
                t.title as track_title,
                a.name as artist_name,
                mf_rep.album_title,
                mf_rep.release_year,
                mf_rep.is_lossless,
                g_agg.genres,
                at_agg.artist_tags
            FROM tracks t
            JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
            JOIN artists a ON ta.artist_id = a.id
            -- Representative owned file for album info: a file here first,
            -- else the copy held at an HQPlayer
            JOIN LATERAL (
                SELECT al.title as album_title, al.release_year, al.id as album_id,
                       av.is_lossless
                FROM owned_files mf
                JOIN album_variants av ON mf.album_variant_id = av.id
                JOIN albums al ON av.album_id = al.id
                WHERE mf.track_id = t.id
                ORDER BY (mf.location = 'local') DESC, mf.arrived_at
                LIMIT 1
            ) mf_rep ON true
            -- Aggregated genres (album-grain, via the representative album)
            LEFT JOIN LATERAL (
                SELECT STRING_AGG(DISTINCT g.name, ', ' ORDER BY g.name) as genres
                FROM album_genres ag
                JOIN genres g ON g.id = ag.genre_id
                WHERE ag.album_id = mf_rep.album_id
            ) g_agg ON true
            -- Aggregated artist tags (top 10 by weight)
            LEFT JOIN LATERAL (
                SELECT STRING_AGG(tg.name, ', ' ORDER BY at2.weight DESC) as artist_tags
                FROM (
                    SELECT tag_id, weight FROM artist_tags
                    WHERE artist_id = a.id
                    ORDER BY weight DESC LIMIT 10
                ) at2
                JOIN tags tg ON at2.tag_id = tg.id
            ) at_agg ON true
            WHERE t.id = ANY(:track_ids)
        """)

        rows = db.execute(query, {"track_ids": track_ids}).fetchall()

        result = {}
        for row in rows:
            parts = []

            # Core metadata
            parts.append(f'Track: "{row.track_title}" by {row.artist_name}')

            album_str = f"Album: {row.album_title}"
            if row.release_year:
                album_str += f" ({row.release_year})"
            parts.append(album_str)

            if row.genres:
                parts.append(f"Genre: {row.genres}")

            if row.is_lossless is not None:
                parts.append(f"Quality: {'Lossless' if row.is_lossless else 'Lossy'}")

            # Tags
            if row.artist_tags:
                parts.append(f"{ARTIST_STYLE}{row.artist_tags}")

            result[row.track_id] = "\n".join(parts)

        return result

    def _get_or_create_model_record(self, db: Session) -> EmbeddingModel:
        """Get or create the embedding model record in DB (deterministic UUID PK)."""
        mid = embedding_model_uuid(self.model_name)
        em = db.query(EmbeddingModel).filter(EmbeddingModel.id == mid).first()
        if not em:
            em = EmbeddingModel(
                id=mid,
                name=self.model_name,
                description=f"Sentence-transformers text embedding model ({self.dimension}d)",
                dimension=self.dimension,
            )
            db.add(em)
            # Committed at once: the run gives way at its seams
            # (device.give_way), and another pass inserting the same id would
            # wait for this transaction while this one waits for that pass
            db.commit()
            logger.info(f"Created embedding model record: {self.model_name}")
        return em

    def generate_all(
        self,
        db: Session,
        limit: Optional[int] = None,
        force: bool = False,
        order_by_date: bool = False,
        max_duration_seconds: Optional[int] = None,
        track_ids: Optional[list] = None,
        worker_id: Optional[int] = None,
        worker_count: Optional[int] = None,
        cancel_flag=None,
    ) -> Dict[str, Any]:
        """
        Generate text embeddings for all tracks (or those missing them).

        Args:
            db: Database session.
            limit: Max tracks to process.
            force: If True, regenerate even if embedding exists.
            order_by_date: If True, process newest tracks first.
            max_duration_seconds: Maximum duration in seconds.
            track_ids: If provided, only process these track IDs.

        Returns:
            Stats dict with processed, success, failed counts.
        """
        import time

        stats = {"processed": 0, "success": 0, "failed": 0}
        start_time = time.time()

        params: Dict[str, Any] = {}
        if track_ids is not None:
            params["filter_track_ids"] = track_ids

        if order_by_date:
            order_clause = "ORDER BY MAX(mf.arrived_at) DESC NULLS LAST"
        else:
            order_clause = "ORDER BY mf.track_id"

        query_sql = f"{pending_sql(force, track_ids is not None)} {order_clause}"
        if limit:
            query_sql += f" LIMIT {limit}"

        rows = db.execute(sa_text(query_sql), params).fetchall()
        pending_track_ids = [r[0] for r in rows]

        # Worker partitioning: each worker takes every Nth item
        if worker_id is not None and worker_count is not None:
            pending_track_ids = pending_track_ids[worker_id::worker_count]

        if not pending_track_ids:
            logger.info("No tracks pending text embedding generation")
            return stats

        logger.info(f"Processing {len(pending_track_ids)} tracks for text embeddings")
        if max_duration_seconds:
            logger.info(f"Time limit: {max_duration_seconds} seconds ({max_duration_seconds/60:.1f} minutes)")

        # The encoder loads at each batch's seam, after its wait for the
        # music — never here, where a pass begun while HQPlayer plays would
        # load it only to give it back at that wait
        model_record = self._get_or_create_model_record(db)

        if force:
            db.execute(
                sa_text("DELETE FROM text_embeddings WHERE track_id = ANY(:ids)"),
                {"ids": pending_track_ids},
            )
            db.commit()     # a seam holds no write (device.give_way)

        from text_embedder import Batches, OutOfMemory, encode_at_seams
        stopped = None
        # Process in batches
        batch_size = self.batch_size
        batches = Batches(len(pending_track_ids), batch_size, cancel_flag,
                          "Generating text embeddings")
        for batch_start in batches:
            # The seam holds no transaction: the flag may wait there while
            # HQPlayer plays (LISTEN-YIELD-1), as a give-way does
            db.commit()
            if cancel_flag and cancel_flag():
                logger.info("Text embeddings cancelled by user")
                break
            # The encoder loads here, after the seam's wait — the pass's
            # first load, or again where a wait gave it back — and a load that
            # fails ends the pass, never once a batch inside the batch's own try
            self.load_model()

            # Check time limit before starting new batch
            if max_duration_seconds:
                elapsed = time.time() - start_time
                if elapsed >= max_duration_seconds:
                    logger.info(f"Time limit reached ({elapsed:.1f}s), stopping gracefully")
                    break

            batch_ids = pending_track_ids[batch_start:batch_start + batch_size]

            # Compose text for batch
            texts_map = self.compose_tracks_text_batch(db, batch_ids)

            if not texts_map:
                stats["failed"] += len(batch_ids)
                continue

            # Prepare ordered lists
            ordered_ids = []
            ordered_texts = []
            for sid in batch_ids:
                if sid in texts_map:
                    ordered_ids.append(sid)
                    ordered_texts.append(texts_map[sid])
                else:
                    stats["failed"] += 1

            if not ordered_texts:
                continue

            # Encode batch
            try:
                encoded = encode_at_seams(self.encode, ordered_texts, db, batches, batch_start)
            except OutOfMemory as e:
                # Every later batch would meet the same full device
                stats["failed"] += len(ordered_ids)
                stopped = str(e)
                break
            except Exception as e:
                logger.error(f"Encoding failed for batch starting at {batch_start}: {e}")
                stats["failed"] += len(ordered_ids)
                continue
            if encoded is None:
                continue    # cut: the seam, then the batch again (Batches)
            embeddings, left_out = encoded

            # Create text embeddings linked to tracks
            batch_vectors, lastfm_tags = [], []
            for i, (sid, vector) in enumerate(zip(ordered_ids, embeddings)):
                if i in left_out:
                    stats["failed"] += 1        # its text did not fit on the device even alone
                    continue
                batch_vectors.append((sid, None, vector))
                lastfm_tags.append(f"\n{ARTIST_STYLE}" in ordered_texts[i])
            written = set(save_vectors(db, "text_embeddings", "track_id", "tracks", model_record.id,
                                       batch_vectors, each={"lastfm_tags": ("boolean[]", lastfm_tags)}))
            stats["success"] += len(written)
            if len(written) < len(batch_vectors):
                # a track the canon merged meanwhile: its survivor is selected next pass
                logger.info(f"Text embeddings: {len(batch_vectors) - len(written)} track(s) merged, "
                            f"removed or embedded while the batch was encoded — not written")

            stats["processed"] += len(batch_ids)

            # Commit after each batch
            db.commit()

        said = f"{stats['success']} success, {stats['failed']} failed"
        if stopped is not None:
            # A pass that stopped is not complete: what it left is selected again next time
            stats["stopped"] = stopped
            logger.error(f"Text embedding generation stopped: {said}, the rest left for the next "
                         f"pass — {stopped}")
        elif stats["failed"]:
            logger.warning(f"Text embedding generation finished with failures: {said}")
        else:
            logger.info(f"Text embedding generation complete: {said}")

        return stats


def generate_text_embeddings(
    limit: Optional[int] = None,
    batch_size: Optional[int] = None,
    force: bool = False,
    order_by_date: bool = False,
    max_duration_seconds: Optional[int] = None,
    track_ids: Optional[list] = None,
    worker_id: Optional[int] = None,
    worker_count: Optional[int] = None,
    cancel_flag=None,
) -> Dict[str, Any]:
    """
    Convenience function to generate text embeddings.

    Args:
        limit: Max tracks to process.
        batch_size: Override default batch size.
        force: Regenerate even if already exists.
        order_by_date: If True, process newest tracks first.
        max_duration_seconds: Maximum duration in seconds.
        track_ids: If provided, only process these track IDs.

    Returns:
        Statistics dictionary.
    """
    generator = TextEmbeddingGenerator(batch_size=batch_size)
    with get_db_context() as db:
        return generator.generate_all(
            db, limit=limit, force=force, order_by_date=order_by_date,
            max_duration_seconds=max_duration_seconds, track_ids=track_ids,
            worker_id=worker_id, worker_count=worker_count,
            cancel_flag=cancel_flag,
        )
