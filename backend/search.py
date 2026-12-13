"""
Search service for Sautium.
Provides similarity search (by media file ID or text) and metadata filtering
using pgvector cosine similarity over CLAP embeddings.

Uses the canonical schema: tracks → media_files → album_variants → albums.
Returns media_file.id as the track ID (needed for playback).
"""

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

import zero_shot
from config import settings
from ensemble_instruments import present_instruments, threshold_for
from sql_queries import (
    MEDIA_FILE_SELECT, MEDIA_FILE_FROM,
    EMBEDDING_SIMILARITY_SELECT, EMBEDDING_SIMILARITY_FROM,
)

logger = logging.getLogger(__name__)

# The similarity queries keep only owned rows (the media_files LATERAL) and
# take their LIMIT straight off the HNSW order: without an iterative scan the
# index hands over hnsw.ef_search rows (40) and the join keeps what is owned
# of them — none, where imported vectors lie nearer (OWNED-KNN-1, B-421).
# strict_order: that order is the answer's. The min_similarity bound cuts
# outside the LIMIT, where it keeps the same prefix of that order: inside, the
# scan would walk to hnsw.max_scan_tuples whenever fewer rows clear it, as a
# CLAP text query's mostly do. A selective filter (--artist, --genre) still
# walks to that cap: it is what the answer asks. SET LOCAL ends with the
# caller's transaction.
_WALK_PAST_REFUSED = "SET LOCAL hnsw.iterative_scan = strict_order"


def _build_track_result(row) -> Dict[str, Any]:
    """Format a database row into a consistent track result dict."""
    result = {
        "id": row.id,
        "title": row.title,
        "artist": row.artist,
        "album": row.album,
        "genre": row.genre,
        "duration_seconds": float(row.duration_seconds) if row.duration_seconds else None,
        "sample_rate": row.sample_rate if hasattr(row, "sample_rate") else None,
        "bit_depth": row.bit_depth if hasattr(row, "bit_depth") else None,
        "is_lossless": row.is_lossless if hasattr(row, "is_lossless") else None,
        "similarity": round(float(row.similarity), 4) if hasattr(row, "similarity") and row.similarity is not None else None,
    }
    return result


def _apply_filters(filters: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    """
    Build SQL WHERE clauses and params from filter dict.

    Supported keys: artist, album, genre, is_lossless,
                    bpm_min, bpm_max, key, mode, instrument, vocalist, gender, danceable, energy_min.
    Returns (sql_fragment, params_dict).
    """
    clauses = []
    params = {}

    if filters.get("artist"):
        clauses.append("a.name ILIKE :f_artist")
        params["f_artist"] = f"%{filters['artist']}%"

    if filters.get("album"):
        clauses.append("al.title ILIKE :f_album")
        params["f_album"] = f"%{filters['album']}%"

    if filters.get("genre"):
        clauses.append("EXISTS (SELECT 1 FROM media_files mf2 JOIN album_variants av2 ON av2.id = mf2.album_variant_id JOIN album_genres ag ON ag.album_id = av2.album_id JOIN genres g ON g.id = ag.genre_id WHERE mf2.track_id = t.id AND g.name ILIKE :f_genre)")
        params["f_genre"] = f"%{filters['genre']}%"

    if filters.get("is_lossless") is not None:
        clauses.append("mf.is_lossless = :f_lossless")
        params["f_lossless"] = filters["is_lossless"]

    # Audio feature filters (require af alias in query)
    if filters.get("bpm_min"):
        clauses.append("af.bpm >= :f_bpm_min")
        params["f_bpm_min"] = filters["bpm_min"]

    if filters.get("bpm_max"):
        clauses.append("af.bpm <= :f_bpm_max")
        params["f_bpm_max"] = filters["bpm_max"]

    if filters.get("key"):
        clauses.append("af.key = :f_key")
        params["f_key"] = filters["key"]

    if filters.get("mode"):
        clauses.append("af.mode = :f_mode")
        params["f_mode"] = filters["mode"]

    if filters.get("instrument"):
        # raw top-20 storage: key presence alone matches noise-level scores;
        # `?` stays only as the GIN retrieve branch in front of the score check
        lbl = filters["instrument"].lower()
        clauses.append("EXISTS (SELECT 1 FROM track_instruments ti WHERE ti.track_id = t.id"
                       " AND ti.instruments ? :f_instrument"
                       " AND (ti.instruments->>:f_instrument)::float >= :f_instrument_thr)")
        params["f_instrument"] = lbl
        params["f_instrument_thr"] = threshold_for(lbl)

    if filters.get("vocalist"):
        clauses.append("a.is_vocalist = :f_vocalist")
        params["f_vocalist"] = filters["vocalist"]

    if filters.get("gender"):
        clauses.append("a.gender = :f_gender")
        params["f_gender"] = filters["gender"]

    if filters.get("danceable"):
        clauses.append(zero_shot.track_gate_sql("t.id", zero_shot.DANCEABLE, ">= :f_danceable_min"))
        params["f_danceable_min"] = zero_shot.DANCEABLE_MIN

    if filters.get("not_danceable"):
        clauses.append(zero_shot.track_gate_sql("t.id", zero_shot.DANCEABLE, "< :f_danceable_min"))
        params["f_danceable_min"] = zero_shot.DANCEABLE_MIN

    if filters.get("energy_min"):
        clauses.append("af.energy_db >= :f_energy_min")
        params["f_energy_min"] = filters["energy_min"]

    if filters.get("energy_max"):
        clauses.append("af.energy_db <= :f_energy_max")
        params["f_energy_max"] = filters["energy_max"]

    # Pre-filtered track_ids — used by Discovery to scope embedding
    # searches to a fuzzy-filtered candidate set computed in a fast
    # first-stage SQL. List elements are stringified UUIDs; the
    # `::text` cast on `t.id` avoids needing array-element type
    # binding on the param. The list is bounded by the caller
    # (Discovery caps at a few thousand rows).
    if filters.get("track_ids"):
        clauses.append("t.id::text = ANY(:f_track_ids)")
        params["f_track_ids"] = [str(x) for x in filters["track_ids"]]

    sql = (" AND " + " AND ".join(clauses)) if clauses else ""
    return sql, params


def _needs_audio_features_join(filters: Dict[str, Any]) -> bool:
    """Check if any audio feature filters are present."""
    af_keys = {"bpm_min", "bpm_max", "key", "mode", "energy_min", "energy_max"}
    return bool(af_keys & set(filters.keys()))


def search_similar_tracks(
    db: Session,
    track_id: int,
    limit: int = None,
    min_similarity: float = None,
    filters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Find tracks similar to a given media file using cosine similarity.

    Args:
        db: Database session.
        track_id: Source media_file ID.
        limit: Max results to return.
        min_similarity: Minimum similarity score (0-1).
        filters: Optional metadata filters.

    Returns:
        Dict with results list, count, and query_track info.
    """
    limit = limit or settings.default_search_limit
    min_similarity = min_similarity if min_similarity is not None else settings.min_similarity_threshold
    filters = filters or {}

    # Get the source track info
    source_sql = text("""
        SELECT mf.id, t.title, a.name as artist, al.title as album,
               (SELECT g.name FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                WHERE ag.album_id = av.album_id ORDER BY ag.count DESC NULLS LAST LIMIT 1) as genre,
               mf.duration_seconds, mf.sample_rate,
               mf.bit_depth, mf.is_lossless, t.id as track_id
        FROM media_files mf
        JOIN tracks t ON mf.track_id = t.id
        JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
        JOIN artists a ON ta.artist_id = a.id
        JOIN album_variants av ON mf.album_variant_id = av.id
        JOIN albums al ON av.album_id = al.id
        WHERE mf.id = :track_id
    """)
    source_row = db.execute(source_sql, {"track_id": track_id}).fetchone()

    if not source_row:
        return {"error": f"Track {track_id} not found", "results": [], "count": 0}

    # Check the track has an embedding
    emb_check = db.execute(
        text("SELECT id FROM embeddings WHERE track_id = :track_id"),
        {"track_id": source_row.track_id},
    ).fetchone()

    if not emb_check:
        return {"error": f"Track {track_id} has no embedding", "results": [], "count": 0}

    query_track = {
        "id": source_row.id,
        "title": source_row.title,
        "artist": source_row.artist,
        "album": source_row.album,
        "genre": source_row.genre,
    }
    return _similar_by_track_embedding(
        db, source_row.track_id, query_track, limit, min_similarity, filters)


def _similar_by_track_embedding(
    db: Session,
    source_track_uuid: str,
    query_track: Dict[str, Any],
    limit: int,
    min_similarity: float,
    filters: Dict[str, Any],
) -> Dict[str, Any]:
    """Embedding KNN from a source track UUID's vector, returning representative
    OWNED media_files (the legacy contract — shared by the media_file_id entry
    point, the track-UUID one, and text search). The Now Playing 'Similar' shelf
    does NOT come through here — it uses the two-tier scorer in
    track_similarity.py (mean↔mean ranking is concentrated post-mean-flip)."""
    filter_sql, filter_params = _apply_filters(filters)
    af_join = "LEFT JOIN audio_features af ON t.id = af.track_id" if _needs_audio_features_join(filters) else ""
    similarity_sql = text(f"""
        WITH target AS (
            SELECT e.vector
            FROM embeddings e
            WHERE e.track_id = :track_id
        )
        SELECT * FROM (
            {EMBEDDING_SIMILARITY_SELECT},
                   1 - (e.vector <=> (SELECT vector FROM target)) as similarity
            {EMBEDDING_SIMILARITY_FROM}
            {af_join}
            WHERE t.id != :track_id
              {filter_sql}
            ORDER BY e.vector <=> (SELECT vector FROM target)
            LIMIT :limit
        ) nearest
        WHERE similarity >= :min_similarity
        ORDER BY similarity DESC
    """)
    params = {"track_id": source_track_uuid, "min_similarity": min_similarity, "limit": limit}
    params.update(filter_params)
    db.execute(text(_WALK_PAST_REFUSED))
    rows = db.execute(similarity_sql, params).fetchall()
    results = [_build_track_result(row) for row in rows]
    return {"results": results, "count": len(results), "query_track": query_track}



def search_by_text(
    db: Session,
    query_text: str,
    limit: int = None,
    min_similarity: float = None,
    filters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Search tracks by text description using CLAP text-to-audio embeddings.

    Args:
        db: Database session.
        query_text: Natural language description.
        limit: Max results to return.
        min_similarity: Minimum similarity score (0-1).
        filters: Optional metadata filters.

    Returns:
        Dict with results list, count, and query_text.
    """
    import model_cache

    limit = limit or settings.default_search_limit
    min_similarity = min_similarity if min_similarity is not None else settings.min_similarity_threshold
    filters = filters or {}

    # Generate text embedding via cached CLAP model
    generator = model_cache.get_model("clap", model_cache.LOADERS["clap"])
    text_vector = generator.text_to_embedding(query_text)

    qvec = _to_vector_param(text_vector)

    filter_sql, filter_params = _apply_filters(filters)
    af_join = "LEFT JOIN audio_features af ON t.id = af.track_id" if _needs_audio_features_join(filters) else ""

    similarity_sql = text(f"""
        SELECT * FROM (
            {EMBEDDING_SIMILARITY_SELECT},
                   1 - (e.vector <=> CAST(:qvec AS vector)) as similarity
            {EMBEDDING_SIMILARITY_FROM}
            {af_join}
            WHERE true {filter_sql}
            ORDER BY e.vector <=> CAST(:qvec AS vector)
            LIMIT :limit
        ) nearest
        WHERE similarity >= :min_similarity
        ORDER BY similarity DESC
    """)

    params = {"qvec": qvec, "min_similarity": min_similarity, "limit": limit}
    params.update(filter_params)

    db.execute(text(_WALK_PAST_REFUSED))
    rows = db.execute(similarity_sql, params).fetchall()

    results = [_build_track_result(row) for row in rows]

    return {"results": results, "count": len(results), "query_text": query_text}



def _build_feature_result(row) -> Dict[str, Any]:
    """Format a database row from feature search into a result dict."""
    return {
        "id": row.id,
        "title": row.title,
        "artist": row.artist,
        "album": row.album,
        "genre": row.genre,
        "is_lossless": row.is_lossless if hasattr(row, "is_lossless") else None,
        "duration_seconds": float(row.duration_seconds) if row.duration_seconds else None,
        "bpm": float(row.bpm) if row.bpm else None,
        "key": row.key,
        "mode": row.mode,
        "vocal_score": row.vocal_score,
        "danceability": row.danceability,
        "instruments": present_instruments(row.instruments) if hasattr(row, "instruments") else None,
    }


def search_by_features(
    db: Session,
    filters: Dict[str, Any],
    limit: int = None,
) -> Dict[str, Any]:
    """
    Search tracks by audio features (BPM, key, instruments, danceability).

    Args:
        db: Database session.
        filters: Feature filters (bpm_min, bpm_max, key, mode, instrument, vocalist, danceable,
                                  plus standard: artist, genre, is_lossless).
        limit: Max results.

    Returns:
        Dict with results list and count.
    """
    limit = limit or settings.default_search_limit

    filter_sql, filter_params = _apply_filters(filters)

    # Remove leading " AND " for WHERE clause
    where_clause = "WHERE " + filter_sql.lstrip(" AND ") if filter_sql else ""

    query_sql = text(f"""
        SELECT DISTINCT mf.id, t.title, a.name as artist, al.title as album,
               (SELECT g.name FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                WHERE ag.album_id = av.album_id ORDER BY ag.count DESC NULLS LAST LIMIT 1) as genre,
               mf.is_lossless,
               mf.duration_seconds,
               af.bpm, af.key, af.mode,
               round(z.vocal_score::numeric, 3)::float8 AS vocal_score,
               round(z.danceability::numeric, 3)::float8 AS danceability, ti.instruments
        FROM media_files mf
        JOIN tracks t ON mf.track_id = t.id
        JOIN audio_features af ON t.id = af.track_id
        LEFT JOIN track_instruments ti ON ti.track_id = t.id
        LEFT JOIN track_zero_shot z ON z.track_id = t.id
        JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
        JOIN artists a ON ta.artist_id = a.id
        JOIN album_variants av ON mf.album_variant_id = av.id
        JOIN albums al ON av.album_id = al.id
        {where_clause}
        ORDER BY af.bpm, a.name, t.title
        LIMIT :limit
    """)

    params = {"limit": limit}
    params.update(filter_params)

    rows = db.execute(query_sql, params).fetchall()
    results = [_build_feature_result(row) for row in rows]

    return {"results": results, "count": len(results)}



def _encode_enrichment_query(query_text: str) -> "np.ndarray":
    """Encode a text query using the cached enrichment embedding model (BGE-M3)."""
    import model_cache
    gen = model_cache.get_model("enrichment", model_cache.LOADERS["enrichment"])
    from enrichment_embeddings import MAX_TOKENS_PER_CHUNK
    from text_embedder import encode_query
    return encode_query(gen.model, query_text, device=gen.device, max_tokens=MAX_TOKENS_PER_CHUNK)


def _to_vector_param(vector) -> str:
    """Format a vector as a pgvector string parameter for :param::vector binding."""
    return "[" + ",".join(str(float(x)) for x in vector) + "]"


def _get_text_model_id(db: Session):
    """Get embedding model ID from DB. Returns None if not found."""
    row = db.execute(
        text("SELECT id FROM embedding_models WHERE name = :name"),
        {"name": settings.text_embedding_model},
    ).fetchone()
    return row.id if row else None


