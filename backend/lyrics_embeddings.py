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

import hashlib
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

from config import settings
from database import get_db_context
import record_sig as rs
from models import EmbeddingModel
from text_embeddings import coverage_of
from uuid_utils import embedding_model_uuid

logger = logging.getLogger(__name__)

# Max plain_lyrics length to consider valid. Longer texts are almost certainly
# junk (a scraped source's novels, legislation, release lists, before Genius
# went on 2026-12-11). Typical song lyrics are 500-3000 chars; the longest
# legitimate lyrics rarely exceed 5000.
MAX_LYRICS_CHARS = 5000

# Max chunks per track. Even if text is at the limit, cap embedding chunks
# to keep GPU memory bounded and avoid runaway processing.
MAX_CHUNKS_PER_TRACK = 3

# Tokens per chunk (BGE-M3 takes 8192; 2000 for retrieval granularity), by the
# encoder's own count (text_embedder.chunked): under what any device takes
# alone. The bound of a lyrics query too (query_to_embedding, B-18).
MAX_TOKENS_PER_CHUNK = 2000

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


def pending_sql(force: bool = False, filtered: bool = False) -> str:
    """The tracks this step embeds, one row each with its chosen lyric — the
    richest (the caller orders it: `ORDER BY tl.track_id,
    LENGTH(tl.plain_lyrics) DESC`, CHOSEN_ORDER) of those not instrumental
    and not past MAX_LYRICS_CHARS, junk filtered here, never transferred —
    and its source; unless `force`, a track with no vector of its own yet: a
    peer's sealed vector (imported) is replaced by this node's own embedding
    of the text it holds (LYRICS-1 § 5.3); `filtered`, those of
    :filter_track_ids alone.

    Driven from track_lyrics alone. The join to tracks was a pure FK
    existence check, but `ORDER BY t.id LIMIT n` made the planner walk the
    tracks pkey — three million phantom rows — probing for the few thousand
    that have lyrics: 3.9 s per batch against 100 ms (measured). The
    background loop drains this queue and pays it every pass.

    DISTINCT ON: track_lyrics is unique on (track_id, source), so a track
    with texts from two sources (LRCLIB and Genius, until 2026-12-11)
    appeared twice, and the second copy hit
    uq_lyrics_embeddings_track_model_chunk — a failure per batch that the
    background loop reads as "stop draining"."""
    where = [
        "tl.plain_lyrics IS NOT NULL",
        "tl.instrumental = FALSE",
        f"LENGTH(tl.plain_lyrics) <= {MAX_LYRICS_CHARS}",
    ]
    if not force:
        where.append("NOT EXISTS (SELECT 1 FROM lyrics_embeddings le "
                     "WHERE le.track_id = tl.track_id AND NOT le.imported)")
    if filtered:
        where.append("tl.track_id = ANY(:filter_track_ids)")
    return (f"SELECT DISTINCT ON (tl.track_id) tl.track_id, tl.source, tl.plain_lyrics "
            f"FROM track_lyrics tl WHERE {' AND '.join(where)}")


# The text a track's vectors are made from, of the rows pending_sql selects
CHOSEN_ORDER = "ORDER BY tl.track_id, LENGTH(tl.plain_lyrics) DESC"


def coverage(db: Session) -> Dict[str, int]:
    """Tracks whose lyric has its vectors, and those waiting for them."""
    return coverage_of(db, pending_sql)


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


def text_sha256(plain_lyrics: str) -> str:
    """The hash a lyric vector's record names its text by: sha256 of the
    prepared text (record_sig.LYRICS_TEXT_RULE), so a node that holds the
    same lyric can tell its own embedding is of the same text."""
    return hashlib.sha256(prepare_lyrics_text(plain_lyrics).encode("utf-8")).hexdigest()


# The cosine a node's own vector of a text keeps with a peer's sealed one of
# the same text and rule (LYRICS-1 § 5.6): both computed in fp32, and
# anything else — a half-precision encoder, or a precision not recorded.
# Below, the peer's vector is "to be recomputed", never "forged": a text
# edited at LRCLIB since, or another match of it, makes the same. Stored as
# halfvec, a cosine moves by under 1e-4 (measured 2026-12-12 over the
# master's 26k); bf16 against fp32 by up to 1.24e-3 (B-329).
SAME_PRECISION_COSINE = 0.9999
ACROSS_PRECISION_COSINE = 0.998


def recompute_threshold(mine: Optional[str], theirs: Optional[str]) -> float:
    return (SAME_PRECISION_COSINE if mine == theirs == "fp32"
            else ACROSS_PRECISION_COSINE)


def save_lyric_vectors(db: Session, model_id, precision: Optional[str], rows: list) -> Dict[str, int]:
    """Write a batch of this node's own lyric vectors — `rows` are (track
    id, text source, text sha256, chunk index, chunks, vector) — in one
    statement that takes each track's row FOR KEY SHARE, as
    text_embeddings.save_vectors does: a track the canon merged or removed
    while the batch was encoded is skipped, and so is one that holds a vector
    of its own already. A peer's sealed vectors of the track go first: its
    own embedding replaces them (LYRICS-1 § 5.3). Where they were of the
    same text by the same rule, each chunk's cosine with the new one is
    compared against the two precisions' threshold, and a peer's vector that
    misses it is said as one to recompute. Returns {"written": tracks,
    "chunks": rows, "replaced": tracks, "differs": tracks}."""
    if not rows:
        return {"written": 0, "chunks": 0, "replaced": 0, "differs": 0}
    params = {"model": str(model_id), "precision": precision,
              "rule": rs.LYRICS_TEXT_RULE,
              "tracks": [str(r[0]) for r in rows], "sources": [r[1] for r in rows],
              "hashes": [r[2] for r in rows], "chunk": [r[3] for r in rows],
              "chunks": [r[4] for r in rows],
              "vectors": ["[" + ",".join(str(float(x)) for x in r[5]) + "]" for r in rows]}
    new = """SELECT r.* FROM unnest(CAST(:tracks AS uuid[]), CAST(:sources AS text[]),
                                   CAST(:hashes AS text[]), CAST(:chunk AS int[]),
                                   CAST(:chunks AS int[]), CAST(:vectors AS text[]))
                          AS r(track_id, source, sha, chunk_index, chunks, vector)"""
    from desktop.p2p.sync_queries import LOCK_LYRIC_SETS
    db.execute(sa_text(LOCK_LYRIC_SETS.format(tracks="CAST(:tracks AS text[])")), params)
    compared = db.execute(sa_text(f"""
        SELECT le.track_id::text, le.precision::text, le.author_pubkey,
               1 - (le.vector <=> CAST(n.vector AS halfvec(1024))) AS cosine
          FROM ({new}) n
          JOIN lyrics_embeddings le ON le.track_id = n.track_id
                                   AND le.chunk_index = n.chunk_index
         WHERE le.imported AND le.model_id = CAST(:model AS uuid)
           AND le.text_sha256 = n.sha AND le.text_rule = :rule
           AND le.chunks = n.chunks"""), params).fetchall()
    differs = {(t, author) for t, theirs, author, cosine in compared
               if cosine < recompute_threshold(precision, theirs)}
    for t, author in sorted(differs):
        logger.warning("lyrics: author %s's sealed vector of track %s misses this node's own "
                       "embedding of the same text — to be recomputed by its author",
                       author[:16], t[:8])
    replaced = db.execute(sa_text("""
        WITH gone AS (
            DELETE FROM lyrics_embeddings
             WHERE imported AND model_id = CAST(:model AS uuid)
               AND track_id = ANY(CAST(:tracks AS uuid[]))
            RETURNING track_id)
        SELECT count(DISTINCT track_id) FROM gone"""), params).scalar()
    written = db.execute(sa_text(f"""
        INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, chunks,
                                       text_source, text_sha256, text_rule, precision)
        SELECT n.track_id, CAST(:model AS uuid), CAST(n.vector AS halfvec(1024)), n.chunk_index,
               n.chunks, n.source, n.sha, :rule, CAST(:precision AS lyrics_precision)
          FROM ({new}) n
         WHERE n.track_id IN (SELECT id FROM tracks
                               WHERE id = ANY(CAST(:tracks AS uuid[])) FOR KEY SHARE)
           AND NOT EXISTS (SELECT 1 FROM lyrics_embeddings x
                            WHERE x.track_id = n.track_id AND x.model_id = CAST(:model AS uuid))
        ON CONFLICT DO NOTHING
        RETURNING track_id::text"""), params).fetchall()
    return {"written": len({w[0] for w in written}), "chunks": len(written),
            "replaced": int(replaced or 0), "differs": len(differs)}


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

        from device import get_device, text_batch_rows
        self.device = device or get_device()
        self.rows = text_batch_rows(self.device, self.batch_size)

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
        return encode(self.model, texts, batch_size=self.batch_size, device=self.device)

    def query_to_embedding(self, query: str) -> np.ndarray:
        """Encode a search query into a 1024d embedding vector."""
        from text_embedder import encode_query
        return encode_query(self.model, query, device=self.device,
                            max_tokens=MAX_TOKENS_PER_CHUNK)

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

        stats = {"processed": 0, "success": 0, "skipped": 0, "failed": 0, "chunks": 0,
                 "replaced": 0, "differs": 0}
        start_time = time.time()

        params: Dict[str, Any] = {}
        if track_ids is not None:
            params["filter_track_ids"] = track_ids
        # The richest of a track's lyrics, the artist-bio generator's preference
        query_sql = f"{pending_sql(force, track_ids is not None)} {CHOSEN_ORDER}"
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

        import text_embedder
        from text_embedder import Batches, OutOfMemory, chunked, encode_at_seams
        stopped = None
        # Process in batches
        batch_size = self.rows

        total_rows = len(rows)
        total_batches = (total_rows + batch_size - 1) // batch_size

        batches = Batches(total_rows, batch_size, cancel_flag, "Generating lyrics embeddings")
        for batch_start in batches:
            batch_idx = batch_start // batch_size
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
            all_chunks = []  # (track_id, chunk_index, chunk_text)
            texts = {}       # track_id -> (its source, its text's hash, its chunk count)
            for row in batch_rows:
                # Skip junk lyrics (novels, legislation, etc.)
                if len(row.plain_lyrics) > MAX_LYRICS_CHARS:
                    stats["skipped"] += 1
                    continue

                prepared = prepare_lyrics_text(row.plain_lyrics)
                if not prepared.strip():
                    stats["skipped"] += 1
                    continue

                chunks = chunked(self.model, prepared, MAX_TOKENS_PER_CHUNK)[:MAX_CHUNKS_PER_TRACK]
                texts[row.track_id] = (row.source, text_sha256(row.plain_lyrics), len(chunks))
                for ci, chunk in enumerate(chunks):
                    all_chunks.append((row.track_id, ci, chunk))

            if not all_chunks:
                stats["processed"] += len(batch_rows)
                continue

            # Encode all chunks at once
            chunk_texts = [c[2] for c in all_chunks]
            try:
                encoded = encode_at_seams(self.encode, chunk_texts, db, batches, batch_start)
            except OutOfMemory as e:
                # Every later batch would meet the same full device
                stats["failed"] += len(batch_rows)
                stopped = str(e)
                break
            except Exception as e:
                logger.error(f"Encoding failed for batch at {batch_start}: {e}")
                stats["failed"] += len(batch_rows)
                continue
            if encoded is None:
                continue    # cut: the seam, then the batch again (Batches)
            embeddings, left_out = encoded

            # A track a chunk of which did not fit on the device even alone
            # fails whole, the rest of the batch is written
            batch_failed_tracks = {all_chunks[i][0] for i in left_out}
            batch_vectors = [(track_id, *texts[track_id][:2], chunk_index, texts[track_id][2], vector)
                             for (track_id, chunk_index, _text), vector in zip(all_chunks, embeddings)
                             if track_id not in batch_failed_tracks]
            saved = save_lyric_vectors(db, model_record.id,
                                       text_embedder.precision(self.model_name, self.device),
                                       batch_vectors)
            stats["chunks"] += saved["chunks"]
            stats["replaced"] += saved["replaced"]
            stats["differs"] += saved["differs"]
            stats["failed"] += len(batch_failed_tracks)
            stats["success"] += saved["written"]
            unwritten = len({str(r[0]) for r in batch_vectors}) - saved["written"]
            if unwritten:
                # one the canon merged meanwhile: its survivor is selected next pass
                logger.info(f"{unwritten} track(s) merged, removed or embedded while "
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
        stats = generator.generate_all(
            db, limit=limit, force=force, track_ids=track_ids,
            max_duration_seconds=max_duration_seconds,
            worker_id=worker_id, worker_count=worker_count,
            progress_cb=progress_cb,
            cancel_flag=cancel_flag,
        )
    # A vector of its own is a record to seal (sign_audio), once the owner
    # accepted the terms: the notary signs on a producer's wake
    if stats["success"]:
        import notary
        notary.wake("lyrics pass")
    return stats
