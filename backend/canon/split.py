"""Collaboration splitting (Layer 2 — specialized).

Deterministic split of a credit of several names (feat., and vs./pres./…
outside a name MusicBrainz registers whole) into
primary + featured members, with cascading UUID rewrites. `&`/`,`/`and` forms
are kept whole here (real duos): content.compound_parts reads them.
"""
import logging
import re
from collections import defaultdict
from typing import Callable, Container, Iterable, List, Tuple, Optional, Dict

from sqlalchemy import text
from sqlalchemy.orm import Session

from desktop.p2p.mb_slice_queries import JOINING_WORDS, names_around
from uuid_utils import artist_uuid, track_uuid, album_uuid
from canon.identity import (
    _clean_artist_name, _filter_parts, _ensure_artist,
    _update_track_uuid, _update_album_uuid, _merge_album_variants,
    names_a_file, recanonicalize_artist,
)
from canon.match import registered_whole

logger = logging.getLogger(__name__)

# "feat." cuts whatever MusicBrainz registers: a guest is a guest, though it
# holds a few such credits as one artist too (main's decision, 2026-12-24)
_FEATURING = (
    (r'\s+featuring\s+', 'featuring'),
    (r'\s+feat\.?\s+',   'feat.'),
)
_JOINING = tuple((rf'\s+{word}\s+', label) for word, label in JOINING_WORDS)

# '&', ',', 'and', 'with', '/' are NOT split: a compound under them ("Simon & Garfunkel",
# "Hootie & the Blowfish") is just as often a single band as a collaboration, and the only
# way to tell was a Last.fm lookup — non-deterministic across nodes/time, which silently
# forks the artist (hence the track/album) UUID and breaks P2P convergence. Kept WHOLE.



def registered_unless_loading(names: Iterable[str]) -> Container[str]:
    """registered_whole for a reader that may not wait: none while a dump is
    loaded, which locks MusicBrainz's artists as long as it copies them. For a
    person's Play and an import's page; never for a canon pass, which holds the dump's
    lock itself and would take a load waiting behind it for one under way."""
    from discography import _mb_load_in_progress
    return () if _mb_load_in_progress() else registered_whole(names)


def detect_compound_type(
    name: str, registered: Callable[[Iterable[str]], Container[str]] = registered_whole,
) -> Optional[Tuple[str, str, List[str]]]:
    """
    The names a credit joins by feat./ft./vs./pres./aka/meets, its head first.

    A word but "feat." may stand inside the name of one act ("Boy Meets Girl",
    "MC 900 Ft. Jesus"): it cuts only where MusicBrainz registers no name
    around it (mb_slice_queries.names_around, the whole among them), so a name
    with none of them asks nothing. The one rule of every reader of a credit:
    a file's artist, a similar artist, a scrobble, a provider's search.

    `registered` answers which of some names MusicBrainz registers whole
    (canon.match.registered_whole: the rows here). A node without the dump
    holds them once a slice brought them, and cuts until then; the reading of
    a file's artist passes its own, which has MusicBrainz's answer bear a
    slice's row out (canon.occurrence._ArtistReading), a reader that may not
    wait registered_unless_loading.

    Returns:
        ('safe', separator_label, [parts]) — a credit of several names
        None — one name, or a '&'/','/'and' form, kept whole (see the note above)
    """
    cleaned = _clean_artist_name(name)
    inside: Optional[set] = None    # where a joining word stands inside a registered name
    for pattern, label in (*_FEATURING, *_JOINING):
        cuts = list(re.finditer(pattern, cleaned, re.IGNORECASE))
        if cuts and (pattern, label) in _JOINING:
            if inside is None:
                around = names_around(cleaned)
                whole = registered({n for _at, names in around for n in names})
                inside = {at for at, names in around if any(n in whole for n in names)}
            cuts = [m for m in cuts if m.start() not in inside]
        if cuts:
            edges = [0] + [x for m in cuts for x in m.span()] + [len(cleaned)]
            parts = _filter_parts([p for a, b in zip(edges[::2], edges[1::2]) if (p := cleaned[a:b].strip())])
            if len(parts) > 1:
                return ('safe', label, parts)

    return None


# ─── Low-level DB helpers ─────────────────────────────────────────────────


def normalize_compound_artist(
    db: Session,
    compound_id,
    compound_name: str,
    parts: List[str],
    status: str = 'verified_split',
) -> Dict:
    """
    Split compound artist into primary + featured artists.
    Recalculates track/album UUIDs and cascades all FK references — not of a
    compound a file's identity names, whose members are recorded alone.

    Args:
        db: Database session
        compound_id: UUID of the compound artist
        compound_name: Full compound name (e.g. "Beth Hart & Joe Bonamassa")
        parts: Individual names (e.g. ["Beth Hart", "Joe Bonamassa"])
        status: verification_status to set on compound artist

    Returns:
        Stats dict with counts of updated/merged tracks and albums.
    """
    stats = {
        'tracks_updated': 0,
        'albums_updated': 0,
        'tracks_merged': 0,
        'albums_merged': 0,
    }

    compound_str = str(compound_id)
    primary_name = parts[0]
    featured_names = parts[1:]

    # Create individual artists
    primary_id = str(_ensure_artist(db, primary_name))
    featured_ids = [str(_ensure_artist(db, name)) for name in featured_names]

    # Create artist_members entries
    db.execute(text("""
        INSERT INTO artist_members (compound_artist_id, member_artist_id, role)
        VALUES (:cid, :mid, 'primary')
        ON CONFLICT DO NOTHING
    """), {"cid": compound_str, "mid": primary_id})

    for fid, fname in zip(featured_ids, featured_names):
        db.execute(text("""
            INSERT INTO artist_members (compound_artist_id, member_artist_id, role)
            VALUES (:cid, :mid, 'featured')
            ON CONFLICT DO NOTHING
        """), {"cid": compound_str, "mid": fid})

    # An artist a file's identity names keeps its tracks and albums: the
    # members are facts about it (CANON-SYNC-1 Q10)
    named = names_a_file(db, compound_str)

    # ── Process tracks ────────────────────────────────────────────────────
    tracks = [] if named else db.execute(text("""
        SELECT t.id::text, t.title, t.occurrence
        FROM tracks t
        JOIN track_artists ta ON ta.track_id = t.id
        WHERE ta.artist_id = :aid AND ta.role = 'primary'
    """), {"aid": compound_str}).fetchall()

    for old_track_str, title, occurrence in tracks:
        new_track_id = track_uuid(title, primary_name, occurrence)
        new_track_str = str(new_track_id)

        will_merge = (
            old_track_str != new_track_str
            and db.execute(
                text("SELECT 1 FROM tracks WHERE id = :id"), {"id": new_track_str}
            ).fetchone() is not None
        )

        final_id = _update_track_uuid(db, old_track_str, new_track_str)

        if will_merge:
            stats['tracks_merged'] += 1
            logger.debug(f"    Merged track: {title} ({old_track_str} -> {final_id})")
        elif old_track_str != new_track_str:
            stats['tracks_updated'] += 1
            logger.debug(f"    Updated track UUID: {title} ({old_track_str} -> {final_id})")

        # Update artist associations on the final track
        db.execute(text("""
            DELETE FROM track_artists
            WHERE track_id = :tid AND artist_id = :aid
        """), {"tid": final_id, "aid": compound_str})

        db.execute(text("""
            INSERT INTO track_artists (track_id, artist_id, role)
            VALUES (:tid, :aid, 'primary')
            ON CONFLICT DO NOTHING
        """), {"tid": final_id, "aid": primary_id})

        for fid in featured_ids:
            db.execute(text("""
                INSERT INTO track_artists (track_id, artist_id, role)
                VALUES (:tid, :aid, 'featured')
                ON CONFLICT DO NOTHING
            """), {"tid": final_id, "aid": fid})

    # ── Process albums ────────────────────────────────────────────────────
    albums = [] if named else db.execute(text("""
        SELECT a.id::text, a.title, a.loose
        FROM albums a
        JOIN album_artists aa ON aa.album_id = a.id
        WHERE aa.artist_id = :aid AND aa.role = 'primary'
    """), {"aid": compound_str}).fetchall()

    for old_album_str, title, loose in albums:
        new_album_id = album_uuid(title, primary_name, loose)
        new_album_str = str(new_album_id)

        will_merge = (
            old_album_str != new_album_str
            and db.execute(
                text("SELECT 1 FROM albums WHERE id = :id"), {"id": new_album_str}
            ).fetchone() is not None
        )

        final_id = _update_album_uuid(db, old_album_str, new_album_str)

        if will_merge:
            stats['albums_merged'] += 1
            logger.debug(f"    Merged album: {title} ({old_album_str} -> {final_id})")
        elif old_album_str != new_album_str:
            stats['albums_updated'] += 1
            logger.debug(f"    Updated album UUID: {title} ({old_album_str} -> {final_id})")

        # Update artist associations on the final album
        db.execute(text("""
            DELETE FROM album_artists
            WHERE album_id = :aid AND artist_id = :cid
        """), {"aid": final_id, "cid": compound_str})

        db.execute(text("""
            INSERT INTO album_artists (album_id, artist_id, role)
            VALUES (:aid, :pid, 'primary')
            ON CONFLICT DO NOTHING
        """), {"aid": final_id, "pid": primary_id})

        for fid in featured_ids:
            db.execute(text("""
                INSERT INTO album_artists (album_id, artist_id, role)
                VALUES (:aid, :fid, 'featured')
                ON CONFLICT DO NOTHING
            """), {"aid": final_id, "fid": fid})

    # ── Update compound artist metadata ───────────────────────────────────
    db.execute(text("""
        UPDATE artists SET
            verification_status = :status,
            artist_type = 'collaboration',
            raw_name = COALESCE(raw_name, name)
        WHERE id = :id
    """), {"status": status, "id": compound_str})
    # a member's MBID is not the act's: the gender is the bio's word alone
    db.execute(text("SELECT apply_mb_artist_facts(ARRAY[CAST(:id AS uuid)])"), {"id": compound_str})

    logger.info(
        f"  Split '{compound_name}' -> {parts}: "
        f"{stats['tracks_updated']} tracks updated, {stats['tracks_merged']} merged, "
        f"{stats['albums_updated']} albums updated, {stats['albums_merged']} merged"
    )

    return stats


# ─── Two-pass normalization ───────────────────────────────────────────────

