"""
Enrichment embedding generation for artist bios and genre descriptions.

Generates 1024-dimensional text embeddings at entity level (not track level).
Long texts are chunked to MAX_TOKENS_PER_CHUNK of the encoder's own tokens
(text_embedder.chunked), well within the model's 8192.

Pipeline:
  1. Fetch text from artist_bios / genre_descriptions
  2. Strip HTML tags, clean whitespace — a bio as a person reads it, without
     Last.fm's tail (lastfm.bio_text)
  3. Prepend entity context ("Artist: Name. ...")
  4. Chunk if text exceeds model token limit
  5. Encode each chunk → store in corresponding embedding table
"""

import logging
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import numpy as np
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

from config import settings
from database import get_db_context
from lastfm import bio_text, strip_html
from lastfm_layer import BIO_MD5, GENRE_MD5
from models import EmbeddingModel
from text_embeddings import coverage_of, save_vectors
from uuid_utils import embedding_model_uuid

logger = logging.getLogger(__name__)

# Max tokens per chunk. BGE-M3 supports 8192 tokens, use 2000 for good
# retrieval granularity (enough context per chunk, minimal chunking). Counted
# by the encoder itself (text_embedder.chunked) — under what any device takes
# alone — and the bound of a query of these indexes too
# (search._encode_enrichment_query, B-18).
MAX_TOKENS_PER_CHUNK = 2000

# The rule of the text a bio's chunks were made from
# (artist_bio_embeddings.text_rule): 1, Last.fm's answer whole, its link and
# licence included — the same ~25 words at the end of every bio pulled every
# vector together (B-27); 2 (2026-12-05), the bio as lastfm.bio_text reads it.
# A bio whose chunks are of an older rule is embedded again by the pass, its
# old chunks searched until the new ones are written.
BIO_TEXT_RULE = 2


def bio_pending_sql(force: bool = False) -> str:
    """The artists the bio step embeds: a bio and, unless `force`, no chunk
    of this rule (:rule, BIO_TEXT_RULE) made from this text (BIO_MD5). A row
    of Last.fm's page and counts alone holds no text
    (lastfm.store_artist_metadata)."""
    fresh = "" if force else f"""
          AND NOT EXISTS (SELECT 1 FROM artist_bio_embeddings abe
                           WHERE abe.artist_id = a.id AND abe.text_rule = :rule
                             AND (abe.text_md5 = {BIO_MD5} OR abe.text_md5 IS NULL))"""
    return f"""SELECT a.id as artist_id, a.name, ab.content, ab.summary, {BIO_MD5} AS text_md5
          FROM artists a
          JOIN artist_bios ab ON ab.artist_id = a.id AND ab.source = 'lastfm'
         WHERE (ab.content IS NOT NULL OR ab.summary IS NOT NULL){fresh}"""


def genre_pending_sql(force: bool = False) -> str:
    """The genres the wiki step embeds, one row each with its fullest text
    (the caller orders it: `ORDER BY g.id, gd.content IS NOT NULL DESC`): a
    description and, unless `force`, no chunk made from it (GENRE_MD5)."""
    owed = "" if force else f"""
           AND NOT EXISTS (SELECT 1 FROM genre_desc_embeddings gde
                            WHERE gde.genre_id = g.id
                              AND (gde.text_md5 = {GENRE_MD5} OR gde.text_md5 IS NULL))"""
    return f"""SELECT DISTINCT ON (g.id) g.id as genre_id, g.name, gd.content, gd.summary,
                  {GENRE_MD5} AS text_md5
          FROM genres g
          JOIN genre_descriptions gd ON gd.genre_id = g.id AND gd.source = 'lastfm'
         WHERE (gd.content IS NOT NULL OR gd.summary IS NOT NULL){owed}"""


def coverage(db: Session) -> Dict[str, Dict[str, int]]:
    """Artists whose bio has its vectors of this rule and genres whose wiki
    has its own, and those waiting for them."""
    return {"bios": coverage_of(db, bio_pending_sql, {"rule": BIO_TEXT_RULE}),
            "genres": coverage_of(db, genre_pending_sql)}


class _BaseEnrichmentGenerator:
    """Base class for enrichment embedding generators."""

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
        from text_embedder import encode
        return encode(self.model, texts, batch_size=self.batch_size, device=self.device)

    def _get_or_create_model_record(self, db: Session) -> EmbeddingModel:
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


class ArtistBioEmbeddingGenerator(_BaseEnrichmentGenerator):
    """Generate embeddings from artist biographies."""

    def generate_all(
        self,
        db: Session,
        limit: Optional[int] = None,
        force: bool = False,
        progress_cb: Optional[Callable] = None,
        cancel_flag: Optional[Callable] = None,
    ) -> Dict[str, Any]:
        stats = {"processed": 0, "success": 0, "skipped": 0, "failed": 0, "chunks": 0}
        start = time.time()

        # A bio never embedded before one whose chunks are of an older rule,
        # which stay searched meanwhile
        query_sql = f"""{bio_pending_sql(force)}
            ORDER BY EXISTS (SELECT 1 FROM artist_bio_embeddings abe
                              WHERE abe.artist_id = a.id), a.id
        """
        if limit:
            query_sql += f" LIMIT {limit}"

        rows = db.execute(sa_text(query_sql), {"rule": BIO_TEXT_RULE}).fetchall()
        if not rows:
            logger.info("No artists pending bio embedding generation")
            return stats

        logger.info(f"Processing {len(rows)} artist bios for embeddings")
        # The encoder loads at each batch's seam, after its wait for the
        # music — never here, where a pass begun while HQPlayer plays would
        # load it only to give it back at that wait
        model_record = self._get_or_create_model_record(db)

        if force:
            artist_ids = [r.artist_id for r in rows]
            db.execute(
                sa_text("DELETE FROM artist_bio_embeddings WHERE artist_id = ANY(:ids)"),
                {"ids": artist_ids},
            )
            db.commit()     # a seam holds no write (device.give_way)

        from text_embedder import Batches, OutOfMemory, chunked, encode_at_seams
        stopped = None
        # Process in batches
        batches = Batches(len(rows), self.rows, cancel_flag, "Artist bio embeddings")
        for batch_start in batches:
            # The seam holds no transaction: the flag may wait there while
            # HQPlayer plays (LISTEN-YIELD-1), as a give-way does
            db.commit()
            if cancel_flag and cancel_flag():
                break
            # The encoder loads here, after the seam's wait — the pass's
            # first load, or again where a wait gave it back — and a load that
            # fails ends the pass, never once a batch inside the batch's own try
            self.load_model()
            batch_rows = rows[batch_start:batch_start + self.rows]
            all_chunks = []  # (artist_id, chunk_index, chunk_text)
            md5 = {row.artist_id: str(row.text_md5) for row in batch_rows}

            for row in batch_rows:
                cleaned = bio_text(row.summary, row.content)
                if not cleaned:
                    stats["skipped"] += 1
                    continue

                # Prepend context
                text_with_context = f"Artist: {row.name}. {cleaned}"
                chunks = chunked(self.model, text_with_context, MAX_TOKENS_PER_CHUNK)
                for ci, chunk in enumerate(chunks):
                    all_chunks.append((row.artist_id, ci, chunk))

            if not all_chunks:
                stats["processed"] += len(batch_rows)
                continue

            try:
                encoded = encode_at_seams(self.encode, [c[2] for c in all_chunks], db, batches, batch_start)
            except OutOfMemory as e:
                # Every later batch would meet the same full device
                stats["failed"] += len(batch_rows)
                stopped = str(e)
                break
            except Exception as e:
                logger.error(f"Encoding failed: {e}")
                stats["failed"] += len(batch_rows)
                continue
            if encoded is None:
                continue    # cut: the seam, then the batch again (Batches)
            embeddings, left_out = encoded

            # An artist a text of which did not fit on the device even alone fails
            # whole, the rest of the batch is written
            batch_failed = {all_chunks[i][0] for i in left_out}
            batch_vectors = [(artist_id, chunk_index, vector)
                    for (artist_id, chunk_index, _), vector in zip(all_chunks, embeddings)
                    if artist_id not in batch_failed]
            # An older rule's or an older text's chunks give way in the
            # transaction that writes the new ones: a bio is searched by one
            # set or the other
            db.execute(sa_text("DELETE FROM artist_bio_embeddings WHERE artist_id = ANY(CAST(:ids AS uuid[]))"),
                       {"ids": list({str(r[0]) for r in batch_vectors})})
            rows_written = save_vectors(db, "artist_bio_embeddings", "artist_id", "artists",
                                        model_record.id, batch_vectors,
                                        fixed={"text_rule": BIO_TEXT_RULE},
                                        each={"text_md5": ("uuid[]", [md5[r[0]] for r in batch_vectors])})
            stats["chunks"] += len(rows_written)
            written = set(rows_written)
            stats["failed"] += len(batch_failed)
            stats["success"] += len(written)
            unwritten = {str(r[0]) for r in batch_vectors} - written
            if unwritten:
                # one the canon merged meanwhile: its survivor is selected next pass
                logger.info(f"{len(unwritten)} artist(s) merged, removed or embedded while "
                            f"the batch was encoded — not written")
            stats["processed"] += len(batch_rows)
            db.commit()
            if progress_cb:
                done = min(batch_start + self.rows, len(rows))
                progress_cb(f"Phase 2: artist bios {done}/{len(rows)}")

        elapsed = time.time() - start
        said = (f"{stats['success']} artists, {stats['chunks']} chunks, {stats['failed']} failed "
                f"({elapsed:.1f}s)")
        if stopped is not None:
            # A pass that stopped is not done: what it left is selected again next time
            stats["stopped"] = stopped
            logger.error(f"Artist bio embeddings stopped: {said}, the rest left for the next pass — "
                         f"{stopped}")
        elif stats["failed"]:
            logger.warning(f"Artist bio embeddings finished with failures: {said}")
        else:
            logger.info(f"Artist bio embeddings done: {said}")
        return stats


class GenreDescEmbeddingGenerator(_BaseEnrichmentGenerator):
    """Generate embeddings from genre descriptions."""

    def generate_all(
        self,
        db: Session,
        limit: Optional[int] = None,
        force: bool = False,
        progress_cb: Optional[Callable] = None,
        cancel_flag: Optional[Callable] = None,
    ) -> Dict[str, Any]:
        stats = {"processed": 0, "success": 0, "skipped": 0, "failed": 0, "chunks": 0}
        start = time.time()

        query_sql = f"{genre_pending_sql(force)} ORDER BY g.id, gd.content IS NOT NULL DESC"
        if limit:
            query_sql += f" LIMIT {limit}"

        rows = db.execute(sa_text(query_sql)).fetchall()
        if not rows:
            logger.info("No genres pending description embedding generation")
            return stats

        logger.info(f"Processing {len(rows)} genre descriptions for embeddings")
        # The encoder loads at each batch's seam, after its wait for the
        # music — never here, where a pass begun while HQPlayer plays would
        # load it only to give it back at that wait
        model_record = self._get_or_create_model_record(db)

        if force:
            genre_ids = [r.genre_id for r in rows]
            db.execute(
                sa_text("DELETE FROM genre_desc_embeddings WHERE genre_id = ANY(:ids)"),
                {"ids": genre_ids},
            )
            db.commit()     # a seam holds no write (device.give_way)

        from text_embedder import Batches, OutOfMemory, chunked, encode_at_seams
        stopped = None
        batches = Batches(len(rows), self.rows, cancel_flag, "Genre desc embeddings")
        for batch_start in batches:
            # The seam holds no transaction: the flag may wait there while
            # HQPlayer plays (LISTEN-YIELD-1), as a give-way does
            db.commit()
            if cancel_flag and cancel_flag():
                break
            # The encoder loads here, after the seam's wait — the pass's
            # first load, or again where a wait gave it back — and a load that
            # fails ends the pass, never once a batch inside the batch's own try
            self.load_model()
            batch_rows = rows[batch_start:batch_start + self.rows]
            all_chunks = []
            md5 = {row.genre_id: str(row.text_md5) for row in batch_rows}

            for row in batch_rows:
                raw = row.content or row.summary or ""
                cleaned = strip_html(raw)
                if not cleaned:
                    stats["skipped"] += 1
                    continue

                text_with_context = f"Genre: {row.name}. {cleaned}"
                chunks = chunked(self.model, text_with_context, MAX_TOKENS_PER_CHUNK)
                for ci, chunk in enumerate(chunks):
                    all_chunks.append((row.genre_id, ci, chunk))

            if not all_chunks:
                stats["processed"] += len(batch_rows)
                continue

            try:
                encoded = encode_at_seams(self.encode, [c[2] for c in all_chunks], db, batches, batch_start)
            except OutOfMemory as e:
                # Every later batch would meet the same full device
                stats["failed"] += len(batch_rows)
                stopped = str(e)
                break
            except Exception as e:
                logger.error(f"Encoding failed: {e}")
                stats["failed"] += len(batch_rows)
                continue
            if encoded is None:
                continue    # cut: the seam, then the batch again (Batches)
            embeddings, left_out = encoded

            # A genre a text of which did not fit on the device even alone fails
            # whole, the rest of the batch is written
            batch_failed = {all_chunks[i][0] for i in left_out}
            batch_vectors = [(genre_id, chunk_index, vector)
                    for (genre_id, chunk_index, _), vector in zip(all_chunks, embeddings)
                    if genre_id not in batch_failed]
            # A changed text's chunks give way to the new ones, in one transaction
            db.execute(sa_text("DELETE FROM genre_desc_embeddings WHERE genre_id = ANY(CAST(:ids AS uuid[]))"),
                       {"ids": list({str(r[0]) for r in batch_vectors})})
            rows_written = save_vectors(db, "genre_desc_embeddings", "genre_id", "genres",
                                        model_record.id, batch_vectors,
                                        each={"text_md5": ("uuid[]", [md5[r[0]] for r in batch_vectors])})
            stats["chunks"] += len(rows_written)
            written = set(rows_written)
            stats["failed"] += len(batch_failed)
            stats["success"] += len(written)
            unwritten = {str(r[0]) for r in batch_vectors} - written
            if unwritten:
                # one the canon merged meanwhile: its survivor is selected next pass
                logger.info(f"{len(unwritten)} genre(s) merged, removed or embedded while "
                            f"the batch was encoded — not written")
            stats["processed"] += len(batch_rows)
            db.commit()
            if progress_cb:
                done = min(batch_start + self.rows, len(rows))
                progress_cb(f"Phase 2: genre descriptions {done}/{len(rows)}")

        elapsed = time.time() - start
        said = (f"{stats['success']} genres, {stats['chunks']} chunks, {stats['failed']} failed "
                f"({elapsed:.1f}s)")
        if stopped is not None:
            # A pass that stopped is not done: what it left is selected again next time
            stats["stopped"] = stopped
            logger.error(f"Genre desc embeddings stopped: {said}, the rest left for the next pass — "
                         f"{stopped}")
        elif stats["failed"]:
            logger.warning(f"Genre desc embeddings finished with failures: {said}")
        else:
            logger.info(f"Genre desc embeddings done: {said}")
        return stats


# ── Convenience functions ────────────────────────────────────────────────

def generate_artist_bio_embeddings(
    limit: Optional[int] = None, batch_size: Optional[int] = None, force: bool = False,
) -> Dict[str, Any]:
    gen = ArtistBioEmbeddingGenerator(batch_size=batch_size)
    with get_db_context() as db:
        return gen.generate_all(db, limit=limit, force=force)


def generate_genre_desc_embeddings(
    limit: Optional[int] = None, batch_size: Optional[int] = None, force: bool = False,
) -> Dict[str, Any]:
    gen = GenreDescEmbeddingGenerator(batch_size=batch_size)
    with get_db_context() as db:
        return gen.generate_all(db, limit=limit, force=force)


def generate_all_enrichment_embeddings(
    limit: Optional[int] = None, batch_size: Optional[int] = None, force: bool = False,
    progress_cb: Optional[Callable] = None,
    cancel_flag: Optional[Callable] = None,
) -> Dict[str, Dict[str, Any]]:
    """Generate both enrichment embedding types: artist bios, genre descriptions."""
    results: Dict[str, Dict[str, Any]] = {}
    for cls, key in (
        (ArtistBioEmbeddingGenerator, "artist_bios"),
        (GenreDescEmbeddingGenerator, "genre_descs"),
    ):
        if cancel_flag and cancel_flag():
            break
        gen = cls(batch_size=batch_size)
        with get_db_context() as db:
            results[key] = gen.generate_all(
                db, limit=limit, force=force, progress_cb=progress_cb,
                cancel_flag=cancel_flag,
            )
    return results
