"""
Lyrics embedding generation using sentence-transformers.
Generates 1024-dimensional embeddings from track lyrics for semantic search
by lyrical content ("songs about rain", "love songs", "protest songs").

Pipeline:
  1. Fetch plain_lyrics from track_lyrics (non-instrumental only)
  2. Deduplicate lines (remove repeated choruses/verses)
  3. Remove English stop words
  4. Chunk if text exceeds model token limit (~200 tokens)
  5. Encode each chunk → store in lyrics_embeddings with chunk_index
"""

import logging
import math
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session
from tqdm import tqdm

from config import settings
from database import get_db_context
from models import EmbeddingModel
from text_embeddings import save_vectors
from uuid_utils import embedding_model_uuid

logger = logging.getLogger(__name__)

# Max plain_lyrics length to consider valid. Longer texts are almost certainly
# junk from Genius (novels, legislation, release lists). Typical song lyrics
# are 500-3000 chars; the longest legitimate lyrics rarely exceed 5000.
MAX_LYRICS_CHARS = 5000

# Max chunks per track. Even if text is at the limit, cap embedding chunks
# to keep GPU memory bounded and avoid runaway processing.
MAX_CHUNKS_PER_TRACK = 3

# Standard English stop words (~170 words).
# These carry no semantic meaning for lyrics content search.
STOP_WORDS = frozenset({
    "a", "about", "above", "after", "again", "against", "all", "am", "an",
    "and", "any", "are", "aren't", "as", "at", "be", "because", "been",
    "before", "being", "below", "between", "both", "but", "by", "can",
    "can't", "cannot", "could", "couldn't", "did", "didn't", "do", "does",
    "doesn't", "doing", "don't", "down", "during", "each", "few", "for",
    "from", "further", "get", "got", "had", "hadn't", "has", "hasn't",
    "have", "haven't", "having", "he", "he'd", "he'll", "he's", "her",
    "here", "here's", "hers", "herself", "him", "himself", "his", "how",
    "how's", "i", "i'd", "i'll", "i'm", "i've", "if", "in", "into", "is",
    "isn't", "it", "it's", "its", "itself", "let", "let's", "me", "more",
    "most", "mustn't", "my", "myself", "no", "nor", "not", "of", "off",
    "on", "once", "only", "or", "other", "ought", "our", "ours", "ourselves",
    "out", "over", "own", "same", "shan't", "she", "she'd", "she'll",
    "she's", "should", "shouldn't", "so", "some", "such", "than", "that",
    "that's", "the", "their", "theirs", "them", "themselves", "then",
    "there", "there's", "these", "they", "they'd", "they'll", "they're",
    "they've", "this", "those", "through", "to", "too", "under", "until",
    "up", "very", "was", "wasn't", "we", "we'd", "we'll", "we're", "we've",
    "were", "weren't", "what", "what's", "when", "when's", "where",
    "where's", "which", "while", "who", "who's", "whom", "why", "why's",
    "will", "with", "won't", "would", "wouldn't", "you", "you'd", "you'll",
    "you're", "you've", "your", "yours", "yourself", "yourselves",
})


def prepare_lyrics_text(plain_lyrics: str) -> str:
    """
    Prepare lyrics for embedding: deduplicate lines, remove stop words.

    Args:
        plain_lyrics: Raw lyrics text.

    Returns:
        Cleaned text ready for embedding.
    """
    lines = plain_lyrics.strip().split("\n")

    # 1. Deduplicate: preserve order, remove exact repeated lines
    seen = set()
    unique_lines = []
    for line in lines:
        normalized = line.strip().lower()
        if normalized and normalized not in seen:
            seen.add(normalized)
            unique_lines.append(line.strip())

    # 2. Remove stop words
    text = " ".join(unique_lines)
    words = text.split()
    words = [w for w in words if w.lower() not in STOP_WORDS]

    return " ".join(words)


def split_into_balanced_chunks(text: str, max_tokens: int = 2000) -> List[str]:
    """
    Split text into approximately equal chunks that fit within max_tokens.

    Uses rough estimate: 1 token ~ 0.75 words for English text.

    Args:
        text: Input text.
        max_tokens: Max tokens per chunk (BGE-M3 limit is 8192, use 2000 for retrieval granularity).

    Returns:
        List of text chunks (1 element if fits in single chunk).
    """
    words = text.split()
    if not words:
        return []

    # Rough estimate: 1 token ≈ 0.75 words for English
    estimated_tokens = len(words) / 0.75

    if estimated_tokens <= max_tokens:
        return [text]

    # Calculate number of chunks needed
    n_chunks = math.ceil(estimated_tokens / max_tokens)
    # Split words into n equal parts
    chunk_size = math.ceil(len(words) / n_chunks)

    chunks = []
    for i in range(0, len(words), chunk_size):
        chunk = " ".join(words[i : i + chunk_size])
        if chunk:
            chunks.append(chunk)

    return chunks


class LyricsEmbeddingGenerator:
    """Generate embeddings from track lyrics using sentence-transformers."""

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
        """Encode a list of texts into embeddings."""
        from text_embedder import encode
        return encode(self.model, texts, batch_size=self.batch_size, device=self.device,
                      name=self.model_name)

    def query_to_embedding(self, query: str) -> np.ndarray:
        """Encode a search query into a 1024d embedding vector."""
        from text_embedder import encode_query
        return encode_query(self.model, query, device=self.device, name=self.model_name)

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
        track_ids: Optional[list] = None,
        max_duration_seconds: Optional[int] = None,
        worker_id: Optional[int] = None,
        worker_count: Optional[int] = None,
        progress_cb=None,
        cancel_flag=None,
    ) -> Dict[str, Any]:
        """
        Generate lyrics embeddings for tracks with lyrics.

        Args:
            db: Database session.
            limit: Max tracks to process.
            force: If True, delete existing and regenerate.
            track_ids: If provided, only process these track IDs.
            max_duration_seconds: Stop after this many seconds.
            worker_id: Worker index (0-based) for parallel processing.
            worker_count: Total number of workers.

        Returns:
            Stats dict with processed, success, skipped, failed, chunks counts.
        """
        import time

        stats = {"processed": 0, "success": 0, "skipped": 0, "failed": 0, "chunks": 0}
        start_time = time.time()

        # Find tracks with lyrics that need embedding
        # Filter out junk lyrics (> MAX_LYRICS_CHARS) at DB level to avoid
        # transferring megabytes of novels/legislation from Genius API
        #
        # Driven from track_lyrics alone. The join to tracks was a pure FK
        # existence check, but `ORDER BY t.id LIMIT n` made the planner walk
        # the tracks pkey — three million phantom rows — probing for the few
        # thousand that have lyrics: 3.9 s per batch against 100 ms
        # (measured). The background loop drains this queue now and pays it
        # every pass.
        where_parts = [
            "tl.plain_lyrics IS NOT NULL",
            "tl.instrumental = FALSE",
            f"LENGTH(tl.plain_lyrics) <= {MAX_LYRICS_CHARS}",
        ]
        params: Dict[str, Any] = {}

        if not force:
            where_parts.append("""
                NOT EXISTS (SELECT 1 FROM lyrics_embeddings le
                             WHERE le.track_id = tl.track_id)
            """)

        if track_ids is not None:
            where_parts.append("tl.track_id = ANY(:filter_track_ids)")
            params["filter_track_ids"] = track_ids

        where_clause = "WHERE " + " AND ".join(where_parts)

        # DISTINCT ON: track_lyrics is unique on (track_id, source), so a
        # track fetched from both lrclib and genius appears twice, and the
        # second copy hit uq_lyrics_embeddings_track_model_chunk — a failure
        # per batch that the background loop reads as "stop draining". Same
        # richest-field preference the artist-bio generator uses.
        query_sql = f"""
            SELECT DISTINCT ON (tl.track_id) tl.track_id, tl.plain_lyrics
            FROM track_lyrics tl
            {where_clause}
            ORDER BY tl.track_id, LENGTH(tl.plain_lyrics) DESC
        """
        if limit:
            query_sql += f" LIMIT {limit}"

        rows = db.execute(sa_text(query_sql), params).fetchall()

        # Worker partitioning: each worker takes every Nth row
        if worker_id is not None and worker_count is not None:
            rows = rows[worker_id::worker_count]

        if not rows:
            logger.info("No tracks pending lyrics embedding generation")
            return stats

        # Pre-filter: skip rows whose lyrics become empty after cleaning
        # to avoid loading the model for nothing
        viable_rows = []
        for row in rows:
            prepared = prepare_lyrics_text(row.plain_lyrics)
            if prepared.strip():
                viable_rows.append(row)
            else:
                stats["skipped"] += 1
                stats["processed"] += 1

        if not viable_rows:
            logger.info(f"All {len(rows)} tracks skipped after lyrics cleaning (no viable content)")
            return stats

        rows = viable_rows

        logger.info(f"Processing {len(rows)} tracks for lyrics embeddings")
        if max_duration_seconds:
            logger.info(f"Time limit: {max_duration_seconds}s ({max_duration_seconds/60:.1f} min)")

        # The encoder loads at each batch's seam, after its wait for the
        # music — never here, where a pass begun while HQPlayer plays would
        # load it only to give it back at that wait
        model_record = self._get_or_create_model_record(db)

        # If force, delete existing embeddings for these tracks
        if force:
            track_ids_to_delete = [r.track_id for r in rows]
            db.execute(
                sa_text("DELETE FROM lyrics_embeddings WHERE track_id = ANY(:ids)"),
                {"ids": track_ids_to_delete},
            )
            db.commit()     # a seam holds no write (device.give_way)

        from text_embedder import OutOfMemory
        stopped = None
        # Process in batches
        batch_size = self.batch_size

        total_rows = len(rows)
        total_batches = (total_rows + batch_size - 1) // batch_size

        for batch_idx, batch_start in enumerate(tqdm(
            range(0, total_rows, batch_size),
            desc="Generating lyrics embeddings",
            unit="batch",
        )):
            # The seam holds no transaction: the flag may wait there while
            # HQPlayer plays (LISTEN-YIELD-1), as a give-way does
            db.commit()
            if cancel_flag and cancel_flag():
                logger.info("Lyrics embeddings cancelled by user")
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

            if progress_cb:
                done = min(batch_start + batch_size, total_rows)
                elapsed = time.time() - start_time
                if batch_idx > 0:
                    eta = elapsed / batch_idx * (total_batches - batch_idx)
                    eta_str = f", ETA {int(eta)}s"
                else:
                    eta_str = ""
                progress_cb(f"Lyrics emb {done}/{total_rows}{eta_str}")

            batch_rows = rows[batch_start : batch_start + batch_size]

            # Prepare all chunks for this batch
            all_chunks = []  # list of (track_id, chunk_index, chunk_text)
            for row in batch_rows:
                # Skip junk lyrics (novels, legislation, etc. from Genius API)
                if len(row.plain_lyrics) > MAX_LYRICS_CHARS:
                    stats["skipped"] += 1
                    continue

                prepared = prepare_lyrics_text(row.plain_lyrics)
                if not prepared.strip():
                    stats["skipped"] += 1
                    continue

                chunks = split_into_balanced_chunks(prepared)[:MAX_CHUNKS_PER_TRACK]
                for ci, chunk in enumerate(chunks):
                    all_chunks.append((row.track_id, ci, chunk))

            if not all_chunks:
                stats["processed"] += len(batch_rows)
                continue

            # Encode all chunks at once
            chunk_texts = [c[2] for c in all_chunks]
            try:
                embeddings, left_out = self.encode(chunk_texts)
            except OutOfMemory as e:
                # Every later batch would meet the same full device
                stats["failed"] += len(batch_rows)
                stopped = str(e)
                break
            except Exception as e:
                logger.error(f"Encoding failed for batch at {batch_start}: {e}")
                stats["failed"] += len(batch_rows)
                continue

            # A track a chunk of which did not fit on the device even alone
            # fails whole, the rest of the batch is written
            batch_failed_tracks = {all_chunks[i][0] for i in left_out}
            batch_vectors = [(track_id, chunk_index, chunk_text[:500], vector)  # truncated for debug storage
                    for (track_id, chunk_index, chunk_text), vector in zip(all_chunks, embeddings)
                    if track_id not in batch_failed_tracks]
            rows_written = save_vectors(db, "lyrics_embeddings", "track_id", "tracks",
                                        model_record.id, batch_vectors)
            stats["chunks"] += len(rows_written)
            written = set(rows_written)
            stats["failed"] += len(batch_failed_tracks)
            stats["success"] += len(written)
            unwritten = {str(r[0]) for r in batch_vectors} - written
            if unwritten:
                # one the canon merged meanwhile: its survivor is selected next pass
                logger.info(f"{len(unwritten)} track(s) merged, removed or embedded while "
                            f"the batch's lyrics were encoded — not written")
            stats["processed"] += len(batch_rows)

            # Commit after each batch
            db.commit()

        elapsed = time.time() - start_time
        said = (f"{stats['success']} tracks, {stats['chunks']} chunks, {stats['failed']} failed, "
                f"{stats['skipped']} skipped ({elapsed:.1f}s)")
        if stopped is not None:
            # A pass that stopped is not complete: what it left is selected again next time
            stats["stopped"] = stopped
            logger.error(f"Lyrics embedding generation stopped: {said}, the rest left for the next "
                         f"pass — {stopped}")
        elif stats["failed"]:
            logger.warning(f"Lyrics embedding generation finished with failures: {said}")
        else:
            logger.info(f"Lyrics embedding generation complete: {said}")

        return stats


def generate_lyrics_embeddings(
    limit: Optional[int] = None,
    batch_size: Optional[int] = None,
    force: bool = False,
    track_ids: Optional[list] = None,
    max_duration_seconds: Optional[int] = None,
    worker_id: Optional[int] = None,
    worker_count: Optional[int] = None,
    progress_cb=None,
    cancel_flag=None,
) -> Dict[str, Any]:
    """
    Convenience function to generate lyrics embeddings.

    Args:
        limit: Max tracks to process.
        batch_size: Override default batch size.
        force: Regenerate even if already exists.
        track_ids: If provided, only process these track IDs.
        max_duration_seconds: Stop after this many seconds.
        worker_id: Worker index (0-based) for parallel processing.
        worker_count: Total number of workers.
        progress_cb: Callback for progress updates.

    Returns:
        Statistics dictionary.
    """
    generator = LyricsEmbeddingGenerator(batch_size=batch_size)
    with get_db_context() as db:
        return generator.generate_all(
            db, limit=limit, force=force, track_ids=track_ids,
            max_duration_seconds=max_duration_seconds,
            worker_id=worker_id, worker_count=worker_count,
            progress_cb=progress_cb,
            cancel_flag=cancel_flag,
        )
