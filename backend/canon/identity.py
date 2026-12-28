"""Canonical-identity primitives (Layer 2 — shared base).

Deterministic UUID (re)writes and merges for artists / albums / album-variants
via ON UPDATE CASCADE, plus name cleaning. These are the low-level operations
every higher canon layer (split, content, migrations) builds on; this module
imports nothing from the other canon modules (it is the base of the DAG).
"""
import logging
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Set, Tuple
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from credits import lock_credits
from db_pool import id_batches
from desktop.p2p import material
from desktop.p2p.mb_slice_queries import clean_artist_name
from not_analysed import readable_sql
from uuid_utils import artist_uuid, track_uuid, album_uuid
from play_stats import refresh_play_stats
from provenance import ANALYSIS_KINDS, MATERIAL_RANK_SQL

logger = logging.getLogger(__name__)


# One rule with the slice pool, which asks for the names the canon looks up
_clean_artist_name = clean_artist_name


# Placeholder names that are not real artists: dropped from split results, and
# never matched to an artist of MusicBrainz's (canon.match.names_nobody)
PLACEHOLDER_NAMES = {
    'various', 'various artists', 'various artist', 'va',
    'unknown', 'unknown artist',
}


def _filter_parts(parts: List[str]) -> List[str]:
    """Remove placeholder names from split results."""
    return [p for p in parts if p.strip().lower() not in PLACEHOLDER_NAMES]



def _ensure_artist(db: Session, name: str):
    """Get or create artist with deterministic UUID. Returns UUID."""
    from transliterate import latinize
    uid = artist_uuid(name)
    exists = db.execute(
        text("SELECT 1 FROM artists WHERE id = :id"), {"id": str(uid)}
    ).fetchone()
    if not exists:
        db.execute(text("""
            INSERT INTO artists (id, name, name_latin)
            VALUES (:id, :name, :name_latin)
            ON CONFLICT (id) DO NOTHING
        """), {"id": str(uid), "name": name, "name_latin": latinize(name)})
        logger.info(f"  Created artist: {name} ({uid})")
    return uid


# Does this file (`mf`) carry the track's analysis — the material its
# embedding was made from?
_CARRIES_ANALYSIS = """EXISTS (SELECT 1 FROM analysis_sources s
                               JOIN embeddings e ON e.analysis_source_id = s.id
                               WHERE s.media_file_id = mf.id)"""

# The analysis-source ranking of a track's files, over media_files `mf`
# joined to its album_variants `av`. A file that is gone while its copy is here
# (media_files.absent_since), or that no analysis can read (not_analysed), ranks
# last whatever it carries: the analysis follows to the file that is there by
# its fingerprint (provenance.relink_returned_files). A file of a copy that is
# away (album_variants.absent_since) ranks last unless it carries the track's
# analysis: a track with none is analysed from a copy that is here, and one
# analysed already keeps its source while a card is out (nothing reads it,
# nothing is pending, nothing is re-analysed when it goes or comes back).
# Then CD (16-bit lossless) > other lossless > lossy — a better rip is the
# upgrade the passes re-analyse from — then, between equal rips, the file that
# carries the analysis, then the oldest row. The one rule: elect_analysis_source
# and the CLI's bulk recalculation both order by it.
ANALYSIS_SOURCE_ORDER = f"""(mf.absent_since IS NULL AND {readable_sql()}) DESC,
                           (av.absent_since IS NULL OR {_CARRIES_ANALYSIS}) DESC,
                           (mf.bit_depth = 16 AND mf.is_lossless) DESC,
                           mf.is_lossless DESC,
                           {_CARRIES_ANALYSIS} DESC,
                           mf.id"""


def elect_analysis_source(db: Session, track_id) -> None:
    """Designate the best-quality media_file of a track as its analysis source.

    Priority: ANALYSIS_SOURCE_ORDER — a file that is gone or cannot be read
    last, then one of a copy that is away unless it
    carries the track's analysis, then CD (16-bit lossless) > other lossless
    > lossy, then the file carrying the analysis. Two statements —
    losers cleared before the winner is set — because a single UPDATE that flips
    both rows transiently holds two TRUE rows for one track_id, which the partial
    unique index uq_media_files_analysis_source rejects. When the elected file
    differs from the one the current embedding was analyzed from, the embeddings
    pending predicate re-analyzes on the next pass (media_file_id mismatch).

    The media_files one-source-per-track invariant belongs to this base layer;
    the scanner and the merge path (_update_track_uuid) are both callers.
    """
    ranked = f"""
        WITH ranked AS (
            SELECT mf.id,
                   ROW_NUMBER() OVER (ORDER BY {ANALYSIS_SOURCE_ORDER}) as rn
            FROM media_files mf
            JOIN album_variants av ON av.id = mf.album_variant_id
            WHERE mf.track_id = :tid
        )
    """
    db.execute(text(ranked + """
        UPDATE media_files
        SET is_analysis_source = false
        WHERE track_id = :tid AND is_analysis_source
          AND id <> (SELECT id FROM ranked WHERE rn = 1)
    """), {"tid": track_id})
    db.execute(text(ranked + """
        UPDATE media_files
        SET is_analysis_source = true
        WHERE id = (SELECT id FROM ranked WHERE rn = 1)
          AND NOT is_analysis_source
    """), {"tid": track_id})


_SEAL_NULL = "author_pubkey = NULL, signature = NULL, batch_root = NULL, merkle_proof = NULL"

# An album row another author gave with its group (a seed's pick, a share's
# album): the group, its confidence, the title and the year stay as given; no
# derivation of this node's writes one (B-267 (b)). One the author gave with
# no group — a share's owned album that MusicBrainz gave no places — leaves
# that blank to this node: its mint, its cascade, its regroup. Until
# 2026-12-08 (CARRY-BY-ID-1) the test was the author's seal on the row, and
# only an album with a group was ever sealed (sign_audio): the same rows.
# A group the AI canon's album tier gave such a row is this node's own: no
# author ships one (the share and the seed write it as none, AI-CANON-ALBUM).
# Formatted with the row's alias.
AUTHORED_ELSEWHERE = ("({a}.imported AND {a}.musicbrainz_id IS NOT NULL"
                      " AND {a}.mb_match_confidence IS DISTINCT FROM 'ai')")


def _analysis_rank(db: Session, table: str, track_id: str) -> int:
    """Best provenance rank among a track's rows of one analysis kind; -2 =
    none."""
    best = db.execute(text(f"""
        SELECT MAX({MATERIAL_RANK_SQL}) FROM {table} x
        LEFT JOIN analysis_sources s ON s.id = x.analysis_source_id
        WHERE x.track_id = :tid"""), {"tid": track_id}).scalar()
    return -2 if best is None else int(best)


def _shed_track_seals(db: Session, track_id: str, kinds=ANALYSIS_KINDS) -> None:
    """Null the audio seals of a track's analysis of ``kinds``: after a
    rename every kind, after a merge the kinds it moved (_merge_analysis).

    Every seal payload binds the track uuid (segment_payload /
    features_payload / instruments_payload), so after the uuid changed the
    stored signatures verify against a uuid the row no longer carries — the
    track_mbids guard sheds its own on the cascaded track_id change, these
    tables have no track_id in their guard. sign_audio
    re-seals on its next pass; nothing travels unsigned in between."""
    if "embeddings" in kinds:
        db.execute(text(f"""
            UPDATE embedding_segments es SET {_SEAL_NULL}
            FROM embeddings e
            WHERE e.id = es.embedding_id AND e.track_id = :tid
              AND es.signature IS NOT NULL"""), {"tid": track_id})
    for kind in kinds:
        if kind != "embeddings":
            db.execute(text(f"UPDATE {kind} SET {_SEAL_NULL} "
                            "WHERE track_id = :tid AND signature IS NOT NULL"),
                       {"tid": track_id})


def _merge_analysis(db: Session, old: str, new: str) -> None:
    """Move onto ``new`` each analysis kind of ``old`` that ``new`` lacks, or
    holds from worse provenance (the better one wins only where both hold
    the kind, as for lyrics and text embeddings): a merge whose target wins
    on embeddings keeps the old track's features when the target has none.
    The moved rows' seals are shed — every payload binds the track uuid —
    and only theirs: the target's rows of the kinds it kept stay sealed."""
    p = {"old": old, "new": new}
    kinds = [k for k in ANALYSIS_KINDS
             if _analysis_rank(db, k, old) > _analysis_rank(db, k, new)]
    if not kinds:
        return
    _shed_track_seals(db, old, kinds)
    for kind in kinds:
        db.execute(text(f"DELETE FROM {kind} WHERE track_id = :new"), p)
    _move_analysis(db, old, new, kinds)


def _move_analysis(db: Session, old: str, new: str, kinds) -> None:
    """Re-home the old track's analysis of ``kinds`` (embeddings carry their
    segments) and the sources it is linked to onto ``new``, which holds none
    of those kinds.

    A source the target already holds — the same declaration (the print and
    the duration the records' seals bind), the same copy and the same origin
    (UNIQUE NULLS NOT DISTINCT (track_id, chromaprint_key, duration_seconds,
    imported, copy_rank)) — is the same row: the moving records re-point at
    it, the source's group members re-point at the target row's root, and
    the duplicate is dropped. Any other row moves as a row of its own and
    joins the target's group: this node's records and another author's never
    share a row, nor do records of two declarations or of two copies — a
    lossy stream's features never stand for the target's CD. Each
    source that moves joins the target's material group by the rule
    (material.root_among: a twin's group with no comparison, else the first
    row that is one material with it), a moving root bringing its members
    along (they re-point at the target's root: members point at roots,
    never at members); one whose root stays behind is a root of its own
    until it joins."""
    p = {"old": old, "new": new}
    linked = " OR ".join(
        f"EXISTS (SELECT 1 FROM {k} x WHERE x.analysis_source_id = s.id AND x.track_id = :old)"
        for k in kinds)
    moving = {r.id: r for r in db.execute(text(f"""
        SELECT s.id, s.material_of FROM analysis_sources s
         WHERE s.track_id = :old AND ({linked})"""), p).fetchall()}
    dups = db.execute(text("""
        SELECT o.id AS dup, t.id AS target, COALESCE(t.material_of, t.id) AS root
          FROM analysis_sources o
          JOIN analysis_sources t ON t.track_id = :new
                                 AND t.chromaprint_key = o.chromaprint_key
                                 AND t.imported = o.imported
                                 AND t.duration_seconds IS NOT DISTINCT FROM o.duration_seconds
                                 AND t.copy_rank = o.copy_rank
         WHERE o.track_id = :old AND o.id = ANY(:ids)"""),
        {**p, "ids": list(moving)}).fetchall()
    for d in dups:
        for k in kinds:
            db.execute(text(f"UPDATE {k} SET analysis_source_id = :target "
                            "WHERE analysis_source_id = :dup AND track_id = :old"),
                       {**p, "dup": d.dup, "target": d.target})
        db.execute(text("UPDATE analysis_sources SET material_of = :root WHERE material_of = :dup"),
                   {"dup": d.dup, "root": d.root})
        db.execute(text("DELETE FROM analysis_sources WHERE id = :dup"), {"dup": d.dup})
        moving.pop(d.dup)
    if moving:
        ids = list(moving)
        db.execute(text("""
            UPDATE analysis_sources s SET material_of = NULL
             WHERE s.id = ANY(:ids)
               AND EXISTS (SELECT 1 FROM analysis_sources r
                            WHERE r.id = s.material_of AND r.track_id = :old
                              AND r.id <> ALL(:ids))"""), {**p, "ids": ids})
        db.execute(text("UPDATE analysis_sources SET track_id = :new WHERE id = ANY(:ids)"),
                   {**p, "ids": ids})
        for sid in sorted(ids):
            _join_target_group(db, sid, new)
    for k in kinds:
        db.execute(text(f"UPDATE {k} SET track_id = :new WHERE track_id = :old"), p)


def _join_target_group(db: Session, sid: int, track: str) -> None:
    """A moved source, still a root, joins its new track's group — with its
    members."""
    rows = db.execute(text("""
        SELECT id, material_of, chromaprint, duration_seconds FROM analysis_sources
         WHERE track_id = :t ORDER BY id"""), {"t": track}).fetchall()
    me = next(r for r in rows if r.id == sid)
    if me.material_of is not None:
        return
    root = material.root_among(
        me.chromaprint, me.duration_seconds,
        [(r.id, r.material_of, r.chromaprint, r.duration_seconds)
         for r in rows if r.id != sid and r.material_of != sid])
    if root is not None:
        db.execute(text("UPDATE analysis_sources SET material_of = :root "
                        "WHERE id = :sid OR material_of = :sid"), {"root": root, "sid": sid})


def lock_listens(db: Session, *track_ids) -> None:
    """Lock the row of each track that exists until this transaction ends,
    against a listen of it being written (play_stats.TRACK_LISTEN_LOCK_SQL)
    — the tracks of one call in one order; a transaction of many rewrites
    takes them call by call, as it changes them."""
    db.execute(text("SELECT 1 FROM tracks WHERE id = ANY(CAST(:ids AS uuid[])) "
                    "ORDER BY id FOR NO KEY UPDATE"),
               {"ids": sorted({str(t) for t in track_ids})})


def carry_stops(db: Session, old: str, new: str) -> None:
    """The kinds the owner withheld of ``old`` (withheld_records, TERMS-1: a
    rightholder's stop) hold for ``new`` too: the survivor of a merge, and the
    track a file goes to from one that keeps others. Which of the files the
    letter was about is written nowhere, so both tracks stay stopped: one stop
    too many is taken off by hand (`withhold list` names both), one too few
    serves what was asked not to be."""
    db.execute(text("""
        INSERT INTO withheld_records (track_id, kind, note, withheld_at)
        SELECT CAST(:new AS uuid), kind, note, withheld_at FROM withheld_records WHERE track_id = :old
        ON CONFLICT (track_id, kind) DO NOTHING"""), {"old": old, "new": new})


def _update_track_uuid(db: Session, old_id, new_id) -> str:
    """
    Update track UUID via ON UPDATE CASCADE, or merge if target exists.
    Returns the final track UUID.

    Merge moves EVERYTHING the old row holds that the target lacks — files,
    listens, play stats, tracklist slots, recording bindings, stats, lyrics,
    text embeddings, session rows, a spent demo play, the kinds withheld from
    serving — and, per analysis kind, the
    better-provenance analysis of the two (a phantom's sealed lossless-stream
    analysis merging into an owned track that was never analyzed moves
    rather than dies: GPU work nobody re-derives without the audio). Seals
    of whatever changed uuid are shed; sign_audio re-seals.
    """
    old_str = str(old_id)
    new_str = str(new_id)

    if old_str == new_str:
        return new_str

    # A listen of either track being written waits for this change, or this
    # change for it (play_stats.TRACK_LISTEN_LOCK_SQL)
    lock_listens(db, old_str, new_str)
    # The queue holds track uuids of its own, and so does the listen in
    # progress (play tracking keys on them): told at this transaction's
    # commit, on the channel of the file layer's other changes, in the
    # canon's own word — "this track is now that one" — which every slot
    # bound to a file of the old uuid, and the open listen of such a slot,
    # follow in one step (PlaybackManager.rebind_files,
    # playback.tracker.follow). A streamed slot keeps its uuid: its listen,
    # and the stored queue at the next start, read where it went from the
    # word kept in this transaction (track_rewrites, B-146) — whenever they
    # come to it, with no listener up at the word.
    db.execute(text("SELECT pg_notify('sautium_files_removed', :word)"),
               {"word": f"track {old_str} {new_str}"})
    db.execute(text("INSERT INTO track_rewrites (old_id, new_id) VALUES (:old, :new) "
                    "ON CONFLICT (old_id) DO UPDATE "
                    "SET new_id = EXCLUDED.new_id, rewritten_at = EXCLUDED.rewritten_at"),
               {"old": old_str, "new": new_str})

    exists = db.execute(
        text("SELECT 1 FROM tracks WHERE id = :id"), {"id": new_str}
    ).fetchone()

    if not exists:
        # ON UPDATE CASCADE propagates to all child tables
        db.execute(
            text("UPDATE tracks SET id = :new_id WHERE id = :old_id"),
            {"new_id": new_str, "old_id": old_str},
        )
        _shed_track_seals(db, new_str)
    else:
        p = {"new": new_str, "old": old_str}
        # Analysis: per kind, the better provenance — the old row's moves,
        # its seals shed (the payload binds the uuid).
        _merge_analysis(db, old_str, new_str)
        # Structure. Slots: the (album, disc, position) PK can't collide —
        # two tracks never share a slot. Recording bindings: keyed by the
        # recording itself, so they simply follow. The binding's guard sheds
        # its seal on the track_id change.
        db.execute(text("UPDATE album_tracks SET track_id = :new WHERE track_id = :old"), p)
        db.execute(text("UPDATE track_mbids SET track_id = :new WHERE track_id = :old"), p)
        # An artist on both in two roles has the survivor's: its first artist
        # is no guest of its, and its guest no first artist of its
        db.execute(text("""
            INSERT INTO track_artists (track_id, artist_id, role, source)
            SELECT :new, o.artist_id, o.role, o.source FROM track_artists o
             WHERE o.track_id = :old
               AND NOT EXISTS (SELECT 1 FROM track_artists n WHERE n.track_id = :new
                                  AND n.artist_id = o.artist_id AND n.role <> o.role)
            ON CONFLICT (track_id, role, artist_id) DO UPDATE
                    SET source = GREATEST(track_artists.source, EXCLUDED.source)
                  WHERE EXCLUDED.source IS NOT NULL"""), p)
        db.execute(text("""
            INSERT INTO track_credits (track_id, role, artist_id, source, position, written)
            SELECT :new, o.role, o.artist_id, o.source,
                   o.position + COALESCE((SELECT max(x.position) + 1 FROM track_credits x
                                           WHERE x.track_id = :new AND x.role = o.role
                                             AND x.source = o.source), 0),
                   o.written
            FROM track_credits o WHERE o.track_id = :old
            ON CONFLICT DO NOTHING"""), p)
        # a derive the old track still waited for is the survivor's to do:
        # its files move there (credits.derive_composers)
        db.execute(text("""
            INSERT INTO credits_due (track_id) SELECT :new
             WHERE EXISTS (SELECT 1 FROM credits_due WHERE track_id = :old)
            ON CONFLICT (track_id) DO NOTHING"""), p)
        # One-per-(track, key) tables: move what the target lacks.
        db.execute(text("""
            UPDATE track_lyrics tl SET track_id = :new
            WHERE tl.track_id = :old
              AND NOT EXISTS (SELECT 1 FROM track_lyrics x
                               WHERE x.track_id = :new AND x.source = tl.source)"""), p)
        db.execute(text("""
            UPDATE text_embeddings te SET track_id = :new
            WHERE te.track_id = :old
              AND NOT EXISTS (SELECT 1 FROM text_embeddings x
                               WHERE x.track_id = :new AND x.model_id = te.model_id)"""), p)
        # A lyric's vectors are one set a track (a sealed record names its
        # chunk count): the old track's moves whole, or not at all; the
        # guard sheds its seals on the new uuid
        db.execute(text("""
            UPDATE lyrics_embeddings le SET track_id = :new
            WHERE le.track_id = :old
              AND NOT EXISTS (SELECT 1 FROM lyrics_embeddings x
                               WHERE x.track_id = :new AND x.model_id = le.model_id)"""), p)
        db.execute(text("UPDATE session_tracks SET track_id = :new WHERE track_id = :old"), p)
        # an A/B sitting's passage, and the gate's word on a peer's seal of
        # the old track (a re-offer is read under the new one)
        db.execute(text("UPDATE hqp_ab_sittings SET track_id = :new WHERE track_id = :old"), p)
        db.execute(text("""
            INSERT INTO sync_refusals (track_id, seal_digest, gate_rev, reason, refused_at)
            SELECT :new, seal_digest, gate_rev, reason, refused_at FROM sync_refusals WHERE track_id = :old
            ON CONFLICT (track_id, seal_digest) DO NOTHING"""), p)
        db.execute(text("""
            INSERT INTO stream_refusals (track_id, provider_id, provider_ref, heard_source_id, refused_at)
            SELECT :new, provider_id, provider_ref, heard_source_id, refused_at
              FROM stream_refusals WHERE track_id = :old
            ON CONFLICT (track_id, provider_id, provider_ref) DO NOTHING"""), p)
        # the survivor now carries the old track's records
        carry_stops(db, old_str, new_str)
        db.execute(text("UPDATE listening_sessions SET seed_track_id = :new "
                        "WHERE seed_track_id = :old"), p)
        # The demo channel's ledger: one full stream per track, ever
        # (streaming.demo). The survivor keeps the earlier full play of the
        # two, as life_merge does: a fold never opens a second one.
        db.execute(text("""
            INSERT INTO demo_plays (track_id, provider, played_at)
            SELECT :new, provider, played_at FROM demo_plays WHERE track_id = :old
            ON CONFLICT (track_id) DO UPDATE
                    SET played_at = EXCLUDED.played_at, provider = EXCLUDED.provider
                  WHERE EXCLUDED.played_at < demo_plays.played_at"""), p)
        # Per-user data. Drop the moving files' analysis-source flag first —
        # the target keeps its own single source, so the repoint can't trip
        # uq_media_files_analysis_source with two TRUE rows on one track_id
        # (the crash this guards against).
        db.execute(
            text("UPDATE media_files SET is_analysis_source = false "
                 "WHERE track_id = :old AND is_analysis_source"),
            {"old": old_str},
        )
        db.execute(
            text("UPDATE media_files SET track_id = :new WHERE track_id = :old"),
            {"new": new_str, "old": old_str},
        )
        db.execute(
            text("UPDATE hqp_library_files SET track_id = :new WHERE track_id = :old"),
            {"new": new_str, "old": old_str},
        )
        db.execute(
            text("UPDATE listening_history SET track_id = :new WHERE track_id = :old"),
            {"new": new_str, "old": old_str},
        )
        # The survivor's stats are a function of the history it now holds
        # (play_stats) — summing two counter rows was the drift that made the
        # table derived in the first place.
        db.execute(text("DELETE FROM local_play_stats WHERE track_id = :old"), {"old": old_str})
        with db.connection().connection.cursor() as cur:
            refresh_play_stats(cur, [new_str])
        # CASCADE takes whatever lost the merge: the weaker analysis, duplicate
        # stats/lyrics/embeddings, the old associations.
        db.execute(text("DELETE FROM tracks WHERE id = :old"), {"old": old_str})
        # Re-elect one analysis source across the merged files (best quality
        # wins; a better rip that moved in schedules re-analysis via the
        # embeddings pending predicate — asrc.media_file_id no longer matches).
        elect_analysis_source(db, new_str)

    return new_str


def _move_file_analysis(db: Session, media_file_id: int, old: str, new: str) -> None:
    """The analysis made from one file's material moves with the file to
    the track its tags now name — the material is the file's, and the
    chromaprint is the only content address. Only onto a track that holds
    no analysis source yet (a track just minted for the file): a track that
    has its own analysis keeps it, and the moved file is then a copy of it
    for the rule to elect. The moved records' seals are shed: every payload
    binds the track uuid; sign_audio makes them again."""
    if db.execute(text("SELECT 1 FROM analysis_sources WHERE track_id = :new LIMIT 1"),
                  {"new": new}).first():
        return
    sources = list(db.execute(text(
        "SELECT id FROM analysis_sources WHERE media_file_id = :mf AND track_id = :old"),
        {"mf": media_file_id, "old": old}).scalars())
    if not sources:
        return
    p = {"old": old, "new": new, "ids": sources}
    # A member whose root stays behind becomes a root of its own; one whose
    # root moves keeps pointing at it.
    db.execute(text("""UPDATE analysis_sources s SET material_of = NULL
                        WHERE s.id = ANY(:ids) AND s.material_of IS NOT NULL
                          AND s.material_of <> ALL(:ids)"""), p)
    db.execute(text("""UPDATE analysis_sources SET material_of = NULL
                        WHERE track_id = :old AND material_of = ANY(:ids)"""), p)
    for kind in ANALYSIS_KINDS:
        db.execute(text(f"UPDATE {kind} SET track_id = :new "
                        "WHERE track_id = :old AND analysis_source_id = ANY(:ids)"), p)
    db.execute(text("UPDATE analysis_sources SET track_id = :new WHERE id = ANY(:ids)"), p)
    _shed_track_seals(db, new)


def rehome_file_track(db: Session, media_file_id: int, old_track: str, title: str,
                      artist_name: str, split: bool = False, occurrence: int = 1) -> str:
    """A file read again whose tags now name another track (a title or an
    artist fixed in a tag editor): the track a fresh import would place it
    on. When it was its track's last file the track follows it —
    _update_track_uuid renames it, or merges it into a track of the new
    identity that exists (a phantom slot, another rip): listens, sessions,
    lyrics and analysis with it. When the track keeps other files (another
    rip, the HQPlayer's copy) only this file moves, with the analysis made
    from its material (_move_file_analysis) and the stops on the track
    (carry_stops); the listens stay — a listen is of the track. Either way
    the track's primary credit is the tags' artist; the featured credits a
    renamed or merged track brings along, and those of a track the file
    leaves to others, are the caller's settle's to derive again
    (credits.derive_featured) and to drop (occurrence.settle_featured).

    `split` (the re-read batch moves every file of the track to tracks of
    two or more identities — TITLE's values joined, CANON-CLASSICAL-DESIGN
    §1.4): every file goes as one that keeps others goes, the last one too,
    so no walk order decides which movement inherits the whole work; and its
    own listens and evenings go with it. `occurrence` is the file's place among its
    copy's positions of that title (canon.occurrence): a second movement
    titled as the first moves so too. Returns the track the file is on."""
    from transliterate import latinize
    new = str(track_uuid(title, artist_name, occurrence))
    if new == old_track:
        return new
    # the file's listen being written goes against its track before the move
    # or after it, never inside it
    lock_listens(db, old_track, new)
    artist = str(_ensure_artist(db, artist_name))
    keeps_others = split or db.execute(text("""
        SELECT EXISTS (SELECT 1 FROM media_files WHERE track_id = :t AND id <> :mf)
            OR EXISTS (SELECT 1 FROM hqp_library_files WHERE track_id = :t)"""),
        {"t": old_track, "mf": media_file_id}).scalar()
    existed = db.execute(text("SELECT 1 FROM tracks WHERE id = :id"), {"id": new}).first()
    if not existed:
        if keeps_others:
            db.execute(text("INSERT INTO tracks (id, title, title_latin, occurrence) "
                            "VALUES (:id, :t, :tl, :k)"),
                       {"id": new, "t": title, "tl": latinize(title), "k": occurrence})
        else:
            _update_track_uuid(db, old_track, new)
            db.execute(text("UPDATE tracks SET title = :t, title_latin = :tl, occurrence = :k "
                            "WHERE id = :id"),
                       {"id": new, "t": title, "tl": latinize(title), "k": occurrence})
    elif not keeps_others:
        _update_track_uuid(db, old_track, new)
    if keeps_others:
        db.execute(text("UPDATE media_files SET is_analysis_source = false, track_id = :new "
                        "WHERE id = :mf"), {"new": new, "mf": media_file_id})
        _move_file_analysis(db, media_file_id, old_track, new)
        carry_stops(db, old_track, new)
        # what stayed (the new track holds its own analysis): the old track's,
        # no longer of a file of its — pending, and relinked by its print
        db.execute(text("UPDATE analysis_sources SET media_file_id = NULL "
                        "WHERE media_file_id = :mf AND track_id = :old"),
                   {"mf": media_file_id, "old": old_track})
        elect_analysis_source(db, old_track)
    if split:
        # a listen made from this file was of this movement; one with no file
        # (an imported scrobble named the work) stays on the old track
        moved = db.execute(text("UPDATE listening_history SET track_id = :new "
                                "WHERE media_file_id = :mf AND track_id = :old"),
                           {"new": new, "mf": media_file_id, "old": old_track}).rowcount
        if moved:
            from play_stats import refresh_play_stats
            with db.connection().connection.cursor() as cur:
                refresh_play_stats(cur, [old_track, new])
        db.execute(text("UPDATE session_tracks SET track_id = :new "
                        "WHERE media_file_id = :mf AND track_id = :old"),
                   {"new": new, "mf": media_file_id, "old": old_track})
        db.execute(text("UPDATE listening_sessions SET seed_track_id = :new "
                        "WHERE seed_media_file_id = :mf AND seed_track_id = :old"),
                   {"new": new, "mf": media_file_id, "old": old_track})
    db.execute(text("""DELETE FROM track_artists
                        WHERE track_id = :t AND role = 'primary' AND artist_id <> :a"""),
               {"t": new, "a": artist})
    db.execute(text("""INSERT INTO track_artists (track_id, artist_id, role)
                       VALUES (:t, :a, 'primary') ON CONFLICT DO NOTHING"""), {"t": new, "a": artist})
    elect_analysis_source(db, new)
    return new


def keep_marks(db: Session, copy: int, beside: int) -> None:
    """Before files of `beside` come to lie in `copy`: what is gone stays gone
    and what is here stays here. A copy that is gone whole bears the mark
    itself, its files none (scanner._set_aside): where one of the two is here,
    the other's mark goes to its files, and the copy they are all in is here.
    Where both are gone it is gone since the later of the two, and the files
    that went before it say so themselves."""
    p = {"c": copy, "b": beside}
    db.execute(text("""
        UPDATE media_files f SET absent_since = v.absent_since FROM album_variants v, album_variants o
         WHERE f.album_variant_id = v.id AND f.absent_since IS NULL
           AND v.id IN (:c, :b) AND o.id IN (:c, :b) AND o.id <> v.id
           AND v.absent_since IS NOT NULL AND (o.absent_since IS NULL OR o.absent_since > v.absent_since)"""), p)
    db.execute(text("""
        UPDATE album_variants c SET absent_since = CASE WHEN b.absent_since IS NOT NULL
                                                        THEN greatest(c.absent_since, b.absent_since) END
          FROM album_variants b
         WHERE c.id = :c AND b.id = :b AND c.absent_since IS NOT NULL
           AND c.absent_since IS DISTINCT FROM b.absent_since"""), p)


def _merge_album_variants(db: Session, new_album_id: str, *,
                          from_album: str = None, variant_ids: List[int] = None,
                          edition: str = None) -> None:
    """Repoint variants onto ``new_album_id`` honouring the
    UNIQUE(directory_path, album_id, endpoint) key. When a variant's directory already
    holds a variant of the target album (a box-split sibling, or a folder whose
    files canon now unifies), fold the moving variant's media_files into that
    keeper and drop it instead of colliding, each file as here or as gone as it
    was (keep_marks); otherwise repoint in place.

    Source is either every variant of ``from_album`` or an explicit
    ``variant_ids`` list. ``edition`` is stamped on the repoint path."""
    cols = "id, directory_path, hqp_endpoint_id"
    if from_album is not None:
        rows = db.execute(text(
            f"SELECT {cols} FROM album_variants WHERE album_id = :a ORDER BY id"
        ), {"a": from_album}).fetchall()
    else:
        rows = db.execute(text(
            f"SELECT {cols} FROM album_variants WHERE id = ANY(:v) ORDER BY id"
        ), {"v": list(variant_ids)}).fetchall()
    for vid, dir_path, endpoint_id in rows:
        # The key is the directory AT a location: a variant folds only into a
        # keeper of the same endpoint (local rows carry NULL).
        keeper = db.execute(text(
            "SELECT id FROM album_variants "
            "WHERE directory_path = :d AND album_id = :a AND id <> :v "
            "  AND hqp_endpoint_id IS NOT DISTINCT FROM :e"
        ), {"d": dir_path, "a": new_album_id, "v": vid, "e": endpoint_id}).fetchone()
        if keeper:
            keep_marks(db, keeper[0], vid)
            for table in ("media_files", "hqp_library_files"):
                db.execute(text(f"UPDATE {table} SET album_variant_id = :k WHERE album_variant_id = :v"),
                           {"k": keeper[0], "v": vid})
            db.execute(text("DELETE FROM album_variants WHERE id = :v"), {"v": vid})
        elif edition is None:
            db.execute(text("UPDATE album_variants SET album_id = :a WHERE id = :v"),
                       {"a": new_album_id, "v": vid})
        else:
            db.execute(text("UPDATE album_variants SET album_id = :a, edition = :e WHERE id = :v"),
                       {"a": new_album_id, "e": edition, "v": vid})


def rekeyed_album(album_id, title: str, loose: bool, was: str, name: str) -> str:
    """The id of an album one of whose first artists is called ``name`` now,
    ``was`` until then: made anew where his name made it. An album two artists
    share is keyed by one of them (discography._upsert_phantom_album: the one
    whose shelf listed it first), and the other's rename is nothing to it: it
    keeps its id."""
    if str(album_uuid(title, was, loose)) != str(album_id):
        return str(album_id)
    return str(album_uuid(title, name, loose))


def _give_up_record(db: Session, album: str, stays: str) -> List[str]:
    """Of two rows of one title that are two records, ``album`` becomes a row
    of the record ``stays`` holds: its own slots, artists, MusicBrainz genres
    and descriptions go, and its columns say what the other's say. The
    owner's things on it stay. Returns the tracks its slots listed."""
    p = {"album": album, "stays": stays}
    left = db.execute(text("DELETE FROM album_tracks WHERE album_id = :album RETURNING track_id::text"),
                      p).scalars().all()
    db.execute(text("DELETE FROM album_artists WHERE album_id = :album"), p)
    db.execute(text("DELETE FROM album_genres WHERE album_id = :album AND source = 'mb'"), p)
    db.execute(text("DELETE FROM album_descriptions WHERE album_id = :album"), p)
    db.execute(text("""
        UPDATE albums a SET
            title = s.title, title_latin = s.title_latin, latin_read_rev = s.latin_read_rev,
            release_year = s.release_year, label = s.label, catalog_number = s.catalog_number,
            total_tracks = s.total_tracks, cover_url = s.cover_url, imported = s.imported,
            musicbrainz_id = s.musicbrainz_id, mb_match_confidence = s.mb_match_confidence
          FROM albums s WHERE a.id = :album AND s.id = :stays"""), p)
    return left


def _update_album_uuid(db: Session, old_id, new_id, retagged: bool = False) -> str:
    """
    Update album UUID via ON UPDATE CASCADE, or merge if target exists.
    Returns the final album UUID.

    An id is a title and a name, so two records of one title meet in it: both
    rows hold a group, and not one. One record stays, whole, and the other
    goes with its slots' tracks nothing refers to any more (ORPHAN_TRACK_SQL):
    the record of the row that has copies where the other has none — they were
    matched to it —, else the target's; and the target's where another author
    gave it (AUTHORED_ELSEWHERE), or where the copies are its by their tags
    now (``retagged``, the scanner's move). What is the owner's is of both:
    the copies, the sessions, his refusals and rating, a seed pick.
    """
    old_str = str(old_id)
    new_str = str(new_id)

    if old_str == new_str:
        return new_str

    exists = db.execute(
        text("SELECT 1 FROM albums WHERE id = :id"), {"id": new_str}
    ).fetchone()

    if not exists:
        db.execute(
            text("UPDATE albums SET id = :new_id WHERE id = :old_id"),
            {"new_id": new_str, "old_id": old_str},
        )
    else:
        # Merge: one record of the two rows' (gives_up), then move album
        # variants to target (folding same-directory siblings), then everything
        # else the target lacks — tracklist slots (a slot the target already
        # fills is the target's), artist links, genres, descriptions, refused
        # groups, session origins and slots;
        # fill blank canon fields from the old row — the group with its
        # confidence as one row's pair; none of a target another author gave
        # (AUTHORED_ELSEWHERE); an external cover only where no file of the
        # merged album carries art (the page prefers the url, and the
        # discography's reconcile clears it there); the owner's rating where
        # the target has none — then delete old.
        sealed = AUTHORED_ELSEWHERE.format(a="n")
        p = {"new": new_str, "old": old_str}
        # The AI canon's group is a judgment, no evidence of two records
        gives_up = db.execute(text(f"""
            SELECT CASE WHEN NOT :retagged AND NOT {sealed}
                         AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = o.id)
                         AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = n.id)
                        THEN n.id ELSE o.id END::text
              FROM albums n, albums o
             WHERE n.id = :new AND o.id = :old AND n.musicbrainz_id <> o.musicbrainz_id
               AND n.mb_match_confidence IS DISTINCT FROM 'ai'
               AND o.mb_match_confidence IS DISTINCT FROM 'ai'"""), {**p, "retagged": retagged}).scalar()
        _merge_album_variants(db, new_str, from_album=old_str)
        left = [] if gives_up is None else _give_up_record(
            db, gives_up, stays=old_str if gives_up == new_str else new_str)
        db.execute(text("""
            UPDATE album_tracks at2 SET album_id = :new
            WHERE at2.album_id = :old
              AND NOT EXISTS (SELECT 1 FROM album_tracks x
                               WHERE x.album_id = :new AND x.disc = at2.disc
                                 AND x.position = at2.position)"""), p)
        db.execute(text("""
            INSERT INTO album_artists (album_id, artist_id, role, mbid)
            SELECT :new, artist_id, role, mbid FROM album_artists WHERE album_id = :old
            ON CONFLICT DO NOTHING"""), p)
        db.execute(text("""
            INSERT INTO album_genres (album_id, genre_id, source, count)
            SELECT :new, genre_id, source, count FROM album_genres WHERE album_id = :old
            ON CONFLICT DO NOTHING"""), p)
        db.execute(text("""
            UPDATE album_descriptions ad SET album_id = :new
            WHERE ad.album_id = :old
              AND NOT EXISTS (SELECT 1 FROM album_descriptions x
                               WHERE x.album_id = :new AND x.source = ad.source)"""), p)
        # the owner's own "Not this one" to a group (ai_album.refuse_pick)
        db.execute(text("""
            INSERT INTO ai_album_refusals (album_id, mbid, refused_at, turned)
            SELECT :new, mbid, refused_at, turned FROM ai_album_refusals WHERE album_id = :old
            ON CONFLICT DO NOTHING"""), p)
        db.execute(text("""
            UPDATE seed_picks sp SET album_id = :new
            WHERE sp.album_id = :old
              AND NOT EXISTS (SELECT 1 FROM seed_picks x WHERE x.album_id = :new)"""), p)
        db.execute(text("UPDATE listening_sessions SET origin_album_id = :new "
                        "WHERE origin_album_id = :old"), p)
        db.execute(text("UPDATE session_tracks SET album_id = :new "
                        "WHERE album_id = :old"), p)
        # The group and its confidence are one row's pair, never two rows'
        # halves: a confidence names the tier that bound ITS group (B-436). The
        # target's pair stays when it holds a group — another author's
        # (AUTHORED_ELSEWHERE) always —, unless that group is the AI canon's
        # and the old row holds one on other grounds: a judgment yields to
        # it, as to a deterministic tier's verdict, and the old row's
        # MusicBrainz genres (moved above) stay with the group they came
        # from; nor when both hold the same group and only the old row names
        # its matcher (a copy re-ided onto its group's mint, the editions
        # step's path): that pair is the old row's, its label kept. Otherwise
        # the old row's pair.
        old_pair = ("(n.musicbrainz_id IS NULL"
                    " OR (n.mb_match_confidence = 'ai' AND o.musicbrainz_id IS NOT NULL"
                    " AND o.mb_match_confidence IS DISTINCT FROM 'ai')"
                    " OR (n.musicbrainz_id = o.musicbrainz_id AND n.mb_match_confidence IS NULL"
                    f" AND NOT {sealed}))")
        db.execute(text(f"""
            UPDATE albums n SET
                musicbrainz_id = CASE WHEN {old_pair} THEN o.musicbrainz_id ELSE n.musicbrainz_id END,
                mb_match_confidence = CASE WHEN {old_pair} THEN o.mb_match_confidence
                                           ELSE n.mb_match_confidence END,
                release_year = CASE WHEN {sealed} THEN n.release_year
                                    ELSE COALESCE(n.release_year, o.release_year) END,
                cover_url = CASE WHEN EXISTS (
                                     SELECT 1 FROM album_variants av
                                       JOIN media_files mf ON mf.album_variant_id = av.id
                                      WHERE av.album_id = n.id AND mf.cover_id IS NOT NULL)
                                 THEN NULL ELSE COALESCE(n.cover_url, o.cover_url) END,
                user_rating = COALESCE(n.user_rating, o.user_rating)
            FROM albums o WHERE n.id = :new AND o.id = :old"""), p)
        rated = db.execute(text("""
            SELECT n.user_rating, o.user_rating FROM albums n, albums o
             WHERE n.id = :new AND o.id = :old AND n.user_rating <> o.user_rating"""), p).first()
        if rated:
            logger.warning("two rows of one album were rated %s and %s: the first stays, that of the row the "
                           "other goes into (%s)", *rated, new_str)
        db.execute(text("DELETE FROM albums WHERE id = :old"), {"old": old_str})
        if left:
            db.execute(text("DELETE FROM tracks t WHERE t.id = ANY(CAST(:t AS uuid[])) "
                            f"AND {ORPHAN_TRACK_SQL.format(t='t')}"), {"t": left})

    return new_str


# A card with nothing of its own: no release of MusicBrainz's, no file on it,
# and every song of its tracklist in the files of other cards (an `albums` row
# aliased al). All three, and never a pick of the seed's or another node's
# record: anything short of it stays.
_LEFT_CARD = """al.musicbrainz_id IS NULL AND NOT al.imported
       AND NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)
       AND NOT EXISTS (SELECT 1 FROM seed_picks p WHERE p.album_id = al.id)
       AND EXISTS (SELECT 1 FROM album_tracks s WHERE s.album_id = al.id)
       AND NOT EXISTS (SELECT 1 FROM album_tracks s WHERE s.album_id = al.id
                          AND NOT EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = s.track_id))"""


# The cards fold_left_cards asks: those of some albums and those that list a
# song of their files, or those of an artist
_LEFT_OF_ALBUMS = """AND al.id IN (
                SELECT unnest(CAST(:of AS uuid[])) UNION
                SELECT s.album_id FROM album_variants v JOIN owned_files f ON f.album_variant_id = v.id
                  JOIN album_tracks s ON s.track_id = f.track_id WHERE v.album_id = ANY(CAST(:of AS uuid[])))"""
_LEFT_OF_ARTIST = "AND al.id IN (SELECT album_id FROM album_artists WHERE artist_id = CAST(:of AS uuid))"


def fold_left_cards(db: Session, files_of: Optional[Iterable[str]] = None, artist: Optional[str] = None) -> int:
    """The cards with nothing of their own (_LEFT_CARD) go into the cards their
    songs are on, each into the one with most of them: listed, one is a record
    offered as missing whose every song the owner has (B-727, "Disc 10" of a
    box). His things go along — sessions, rating, descriptions, refusals; what
    says which record it was does not, for the other is another: its slots,
    credits, genres, year and cover. No file, track, analysis or listen is
    touched. Among the albums of ``files_of`` and those that list a song of
    their files, or the ``artist``'s, or all. Idempotent. Returns how many."""
    if files_of is not None:
        return sum(_fold_left(db, _LEFT_OF_ALBUMS, part) for part in id_batches(sorted({str(a) for a in files_of})))
    return _fold_left(db, _LEFT_OF_ARTIST, str(artist)) if artist is not None else _fold_left(db)


def _fold_left(db: Session, scope: str = "", of=None) -> int:
    left = db.execute(text(f"""
        SELECT al.id::text AS id, al.title, k.id AS into, k.title AS called
          FROM albums al JOIN LATERAL (
               SELECT t.id::text AS id, t.title FROM album_tracks s
                 JOIN owned_files f ON f.track_id = s.track_id
                 JOIN album_variants v ON v.id = f.album_variant_id JOIN albums t ON t.id = v.album_id
                WHERE s.album_id = al.id GROUP BY t.id
                ORDER BY count(DISTINCT s.track_id) DESC, t.loose, t.musicbrainz_id IS NULL, t.id LIMIT 1) k ON TRUE
         WHERE {_LEFT_CARD} {scope}
         ORDER BY al.id"""), {"of": of} if scope else {}).all()
    for card in left:
        for t in ("album_tracks", "album_artists", "album_genres"):
            db.execute(text(f"DELETE FROM {t} WHERE album_id = :a"), {"a": card.id})
        db.execute(text("UPDATE albums SET release_year = NULL, cover_url = NULL WHERE id = :a"), {"a": card.id})
        _update_album_uuid(db, card.id, card.into)
        logger.info("card %r had no release, no file and no song of its own: its songs are on %r", card.title, card.called)
    return len(left)


def rename_albums(db: Session, to: Dict[str, Tuple[str, str]], retagged: bool = False) -> Set[str]:
    """Albums each to a name of its own ({album: (its new id, its title)}), as
    one answer: an id one of them takes and another gives up is free, however
    the two sort — a swap and a chain ("1" to "2", "2" to "3") are what they
    say, and what hangs on an album goes with it. One that stands in another's
    way waits under an id nobody asks for. A card that stands and gives up
    nothing is met as _update_album_uuid meets one and keeps its title, one of
    these that came first among them. Returns the ids a card was met at."""
    from transliterate import latinize
    taken = {new for new, _title in to.values()}
    now = {album: str(uuid4()) if new != album and album in taken else album for album, (new, _title) in to.items()}
    for album, aside in now.items():
        _update_album_uuid(db, album, aside)
    met = set()
    for album, (new, title) in to.items():
        if new != album and db.execute(text("SELECT 1 FROM albums WHERE id = :id"), {"id": new}).scalar():
            met.add(new)
        _update_album_uuid(db, now[album], new, retagged)
        if new not in met:
            db.execute(text("UPDATE albums SET title = :t, title_latin = :tl WHERE id = :id"),
                       {"t": title, "tl": latinize(title), "id": new})
    return met


# The one definition of an orphan track, formatted with the alias of the
# `tracks` row: nothing refers to it — no file, no tracklist slot, no
# analysis, none of the owner's life data (a listen, its stats, a session
# slot or seed, the demo channel's spent listen), no lyrics and no stop on
# serving it (withheld_records: the stop would cascade with the row, and the
# mint of the same uuid5 and the walk's pull would bring the records back
# served). Every deleter
# of tracks uses it: the orphan sweep below, the discography reconcile (and
# through it the explicit phantom-layer removal), the scanner's prune of
# vanished files and its cue supersede. A listen cascades with its track,
# and the reconcile's own copy of this rule lacked that line — opening an
# artist page could delete the owner's listens of a streamed phantom
# (2026-09-24). A NOT EXISTS fragment rather than a SQL function, so the
# planner keeps anti-joins over millions of phantom tracks.
ORPHAN_TRACK_SQL = """
    NOT EXISTS (SELECT 1 FROM media_files o_mf WHERE o_mf.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM hqp_library_files o_hf WHERE o_hf.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM album_tracks o_at WHERE o_at.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM embeddings o_e WHERE o_e.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM audio_features o_af WHERE o_af.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM track_instruments o_ti WHERE o_ti.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM listening_history o_lh WHERE o_lh.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM local_play_stats o_lp WHERE o_lp.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM session_tracks o_st WHERE o_st.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM listening_sessions o_ls WHERE o_ls.seed_track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM demo_plays o_dp WHERE o_dp.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM track_lyrics o_tl WHERE o_tl.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM lyrics_embeddings o_le WHERE o_le.track_id = {t}.id)
    AND NOT EXISTS (SELECT 1 FROM withheld_records o_w WHERE o_w.track_id = {t}.id)
"""


def delete_orphan_tracks(db: Session) -> int:
    """Drop track rows nothing refers to any more (ORPHAN_TRACK_SQL). A
    re-keyed phantom slot (the mint moved it to another uuid) leaves such a
    row behind; a track that carries anything at all is not an orphan and
    stays."""
    res = db.execute(text(f"DELETE FROM tracks t WHERE {ORPHAN_TRACK_SQL.format(t='t')}"))
    return res.rowcount


def repoint_track_artists(db: Session, source: str, target: str) -> None:
    """An artist merging into another takes along the tracks it is on, in
    every role. Where the target is on a track in the same role, the two rows
    are one: whoever says either says it (track_artists.source, MusicBrainz
    before a tag). On a track one of them is the first artist of and the other
    a guest on, he is the first alone."""
    p = {"s": source, "t": target}
    db.execute(text("""
        INSERT INTO track_artists (track_id, artist_id, role, source)
        SELECT track_id, CAST(:t AS uuid), role, source FROM track_artists WHERE artist_id = :s
        ON CONFLICT (track_id, role, artist_id) DO UPDATE
                SET source = GREATEST(track_artists.source, EXCLUDED.source)
              WHERE EXCLUDED.source IS NOT NULL"""), p)
    db.execute(text("""
        DELETE FROM track_artists g USING track_artists p
         WHERE g.artist_id = :t AND g.role = 'featured'
           AND p.track_id = g.track_id AND p.artist_id = g.artist_id AND p.role = 'primary'"""), p)
    db.execute(text("DELETE FROM track_artists WHERE artist_id = :s"), p)


def repoint_credits(db: Session, source: str, target: str) -> None:
    """An artist merging into another takes its credits along: a track's
    (track_credits) and an album's (album_credits, a name of the album's
    MusicBrainz credit). A track credit the target already holds for the same
    track, role and source is the same credit: the source's copy goes. An
    album credit is a place in the album's credit, which the target simply
    takes."""
    p = {"s": source, "t": target}
    db.execute(text("""
        UPDATE track_credits SET artist_id = :t WHERE artist_id = :s
        AND NOT EXISTS (SELECT 1 FROM track_credits x
            WHERE x.track_id = track_credits.track_id AND x.artist_id = :t
              AND x.role = track_credits.role AND x.source = track_credits.source)
    """), p)
    db.execute(text("DELETE FROM track_credits WHERE artist_id = :s"), p)
    db.execute(text("UPDATE album_credits SET artist_id = :t WHERE artist_id = :s"), p)


def repoint_photo_choices(db: Session, source: str, target: str) -> None:
    """An artist merging into another takes along what the owner said of his
    photo: the one he set, unless the target has its own, and the pictures he
    refused. What else he may wear is derived again (artist_photo.recheck)."""
    p = {"s": source, "t": target}
    db.execute(text("""
        UPDATE artist_photos SET artist_id = :t WHERE artist_id = :s AND source = 'owner'
           AND NOT EXISTS (SELECT 1 FROM artist_photos x WHERE x.artist_id = :t AND x.source = 'owner')"""), p)
    db.execute(text("""
        INSERT INTO artist_photo_refusals (artist_id, cover_id, file, refused_at)
        SELECT CAST(:t AS uuid), cover_id, file, refused_at FROM artist_photo_refusals WHERE artist_id = :s
        ON CONFLICT ON CONSTRAINT artist_photo_refusals_once DO NOTHING"""), p)


def repoint_members(db: Session, source: str, target: str) -> None:
    """An artist merging into another takes its place in the collaborations it
    is a member of, and its own members where it is one: a row the canon split
    once (verified_collab) is not split again. A pair the target already holds
    keeps its role, and nobody becomes a member of himself; the source's own
    rows go with it."""
    db.execute(text("""
        INSERT INTO artist_members (compound_artist_id, member_artist_id, role)
        SELECT m.compound, m.member, m.role
          FROM (SELECT CASE WHEN compound_artist_id = :s THEN CAST(:t AS uuid) ELSE compound_artist_id END AS compound,
                       CASE WHEN member_artist_id = :s THEN CAST(:t AS uuid) ELSE member_artist_id END AS member, role
                  FROM artist_members WHERE compound_artist_id = :s OR member_artist_id = :s) m
         WHERE m.compound <> m.member
        ON CONFLICT DO NOTHING"""), {"s": source, "t": target})


def names_a_file(db: Session, artist_id) -> bool:
    """The artist a file's identity names — the primary artist of a track an
    owned file is on. Its name and its tracks are the file identity's
    (canon.occurrence, the one writer: CANON-SYNC-1 Q10); what the canon
    decides of it is written as facts (its MBID, credits, members), never as
    a rename that moves its tracks."""
    return bool(db.execute(text("""
        SELECT EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                        WHERE ta.artist_id = CAST(:a AS uuid) AND ta.role = 'primary')"""),
                           {"a": str(artist_id)}).scalar())


def recanonicalize_artist(db: Session, source_id, canonical_name: str, rekey: bool = False) -> str:
    """Move an artist (and its primary tracks/albums) onto a canonical name.

    Generalises the clean-pass rename/merge to an arbitrary target name
    (e.g. an MB-canonical "Björk" / "Jean‐Michel Jarre"). Target row absent
    → rename via CASCADE; present → merge into it (track/album UUIDs are
    recomputed and merged, preserving listening_history + play stats via
    _update_track_uuid). Returns the canonical artist id. The MB merge
    primitive (reused by merge-on-MBID-collision). Stamps last_mb_sync where
    neither row names a file: of one that does it says what its own canon pass
    decided, which a merge must not (L2 — it marked done an artist no pass had
    taken, and nothing asked his new album again).

    Similar/bio/tag rows pointing at the deleted source fall away by
    CASCADE — same as the existing clean-pass merge; they re-derive on
    enrichment of the canonical artist.

    An artist a file's identity names (names_a_file) is never moved: it is
    returned as it is, the caller's facts (its MBID) written
    onto it — except by `rekey`, the identity rule's own merge of rows one
    name folds to under the new rule (canon.migrations), which the reading
    would reach the same way.
    """
    source_str = str(source_id)
    if not rekey and source_str != str(artist_uuid(canonical_name)) and names_a_file(db, source_str):
        return source_str
    # The derives' lock first, before any row the merge writes: a derive that
    # names the source row commits before the re-point reads, or comes after
    # the delete — between the two its credit failed the delete on the
    # RESTRICT key and rolled the merge back (B-292)
    lock_credits(db)
    canonical_id = str(_ensure_artist(db, canonical_name))

    # The watermark of a row that names a file is its own canon pass's word (L2):
    # the merged row keeps the older of the two, due where either was
    files, due, mark = db.execute(text("""
        SELECT count(*), bool_or(a.last_mb_sync IS NULL), min(a.last_mb_sync) FROM artists a
         WHERE a.id IN (CAST(:s AS uuid), CAST(:t AS uuid)) AND EXISTS (
               SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                WHERE ta.artist_id = a.id AND ta.role = 'primary')"""),
        {"s": source_str, "t": canonical_id}).fetchone()

    def _stamp():
        # MBID lives in artist_mbids now — name-normalization no longer assigns it.
        db.execute(text("UPDATE artists SET last_mb_sync = CASE WHEN :files THEN CAST(:mark AS timestamptz) "
                        "ELSE now() END WHERE id = :id"),
                   {"id": canonical_id, "files": files > 0, "mark": None if due else mark})

    if source_str == canonical_id:
        _stamp()
        return canonical_id

    # Recompute primary tracks/albums under the canonical name (merges if
    # the canonical-named UUID already exists).
    tracks = db.execute(text("""
        SELECT t.id::text, t.title, t.occurrence FROM tracks t
        JOIN track_artists ta ON ta.track_id = t.id
        WHERE ta.artist_id = :aid AND ta.role = 'primary'
    """), {"aid": source_str}).fetchall()
    for tid, title, occurrence in tracks:
        _update_track_uuid(db, tid, str(track_uuid(title, canonical_name, occurrence)))

    # an album's kind is an input of its id: the artist's loose tracks are
    # re-keyed under the new name, never minted from their display title
    albums = db.execute(text("""
        SELECT a.id::text, a.title, a.loose, ar.name FROM albums a
        JOIN album_artists aa ON aa.album_id = a.id
        JOIN artists ar ON ar.id = aa.artist_id
        WHERE aa.artist_id = :aid AND aa.role = 'primary'
    """), {"aid": source_str}).fetchall()
    for aid_, title, loose, was in albums:
        _update_album_uuid(db, aid_, rekeyed_album(aid_, title, loose, was, canonical_name))

    # Repoint every association (any role) source → canonical, skipping
    # rows that would duplicate an existing (entity, canonical, role).
    repoint_track_artists(db, source_str, canonical_id)
    db.execute(text("""
        UPDATE album_artists SET artist_id = :t WHERE artist_id = :s
        AND NOT EXISTS (SELECT 1 FROM album_artists x
            WHERE x.album_id = album_artists.album_id AND x.artist_id = :t
              AND x.role = album_artists.role)
    """), {"t": canonical_id, "s": source_str})
    db.execute(text("DELETE FROM album_artists WHERE artist_id = :s"), {"s": source_str})
    repoint_credits(db, source_str, canonical_id)
    repoint_photo_choices(db, source_str, canonical_id)
    repoint_members(db, source_str, canonical_id)
    db.execute(text("DELETE FROM artists WHERE id = :s"), {"s": source_str})

    _stamp()
    return canonical_id


def recanonicalize_album(db: Session, album_id, canonical_title: str,
                         edition: Optional[str] = None) -> str:
    """Move an album onto a canonical title — editions collapse onto one album.

    The album axis of recanonicalize_artist: recompute the album UUID from
    (canonical_title, primary artist) and rename via CASCADE, or merge into the
    canonical album if it already exists (its variants are re-pointed by
    _update_album_uuid). The extracted edition is stamped onto THIS album's
    variant(s) BEFORE the move, so "Super Deluxe" / "Remaster" survive the
    collapse as named variants of the one album. Returns the final album id
    (unchanged when the title was already canonical). MB-independent (Tier-0).
    An artist's loose tracks have no canonical title: left as they are.
    """
    from transliterate import latinize
    aid = str(album_id)
    row = db.execute(text("""
        SELECT ar.name FROM album_artists aa
        JOIN artists ar ON ar.id = aa.artist_id
        JOIN albums al ON al.id = aa.album_id AND NOT al.loose
        WHERE aa.album_id = :aid AND aa.role = 'primary'
        LIMIT 1
    """), {"aid": aid}).fetchone()
    if not row:
        return aid  # no primary artist (or loose tracks) → no title to recompute from; leave as-is
    new_id = str(album_uuid(canonical_title, row[0]))

    if edition:
        db.execute(text(
            "UPDATE album_variants SET edition = :ed "
            "WHERE album_id = :aid AND edition IS NULL"
        ), {"ed": edition, "aid": aid})

    final_id = _update_album_uuid(db, aid, new_id)  # rename, or merge if canonical exists
    db.execute(text("UPDATE albums SET title = :t, title_latin = :tl WHERE id = :id"),
               {"t": canonical_title, "tl": latinize(canonical_title), "id": final_id})
    return final_id


def recanonicalize_album_variants(db: Session, src_album_id, variant_ids: List[int],
                                  canonical_title: str,
                                  edition: Optional[str] = None) -> str:
    """Move a SUBSET of an album's variants onto their own edition row.

    The per-variant sibling of recanonicalize_album. When one album row holds
    several *editions* (different tracklists wrongly collapsed as variants), this
    splits the named variants off onto `album_uuid(canonical_title, primary
    artist)` — a fresh row that inherits the source's release group — while the
    rest stay put. Each edition keeps its own tracklist; true rips (the variants
    sharing one tracklist) are exactly what's left together. Returns the
    destination album id; it EQUALS the source when `canonical_title` is already
    the source's identity (the primary edition stays in place, only relabelled).
    `album_variants.raw_title` is the immutable scan-time title, so the split
    reverses; albums are local-only, never synced. An artist's loose tracks
    have no editions: left as they are.
    """
    from transliterate import latinize
    src = str(src_album_id)
    vids = [int(v) for v in variant_ids]
    if not vids:
        return src
    row = db.execute(text("""
        SELECT ar.name FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id
        JOIN albums al ON al.id = aa.album_id AND NOT al.loose
        WHERE aa.album_id = :a AND aa.role = 'primary'
        ORDER BY ar.id LIMIT 1
    """), {"a": src}).fetchone()
    if not row:
        return src  # no primary artist (or loose tracks) → no title to recompute from; leave as-is
    new_id = str(album_uuid(canonical_title, row[0]))

    if new_id == src:
        # Primary edition stays in place — just (re)label its variants and pin the title.
        db.execute(text("UPDATE album_variants SET edition = :ed WHERE id = ANY(:v)"),
                   {"ed": edition, "v": vids})
        db.execute(text("UPDATE albums SET title = :t, title_latin = :tl WHERE id = :a"),
                   {"t": canonical_title, "tl": latinize(canonical_title), "a": src})
        return src

    if not db.execute(text("SELECT 1 FROM album_variants WHERE album_id = :a AND id <> ALL(:v) LIMIT 1"),
                      {"a": src, "v": vids}).fetchone():
        # Every variant moves: the album itself is re-keyed, and what it holds
        # goes with it — its tracklist, genres, descriptions, seed pick,
        # sessions (_update_album_uuid); a fresh row and the source's delete
        # would leave them behind (B-519: the rip of "Train Keeps a Rolling"
        # re-keyed under its group's title lost its listening sessions' origin).
        if edition is not None:
            db.execute(text("UPDATE album_variants SET edition = :ed WHERE id = ANY(:v)"),
                       {"ed": edition, "v": vids})
        final_id = _update_album_uuid(db, src, new_id)
        db.execute(text("UPDATE albums SET title = :t, title_latin = :tl WHERE id = :id"),
                   {"t": canonical_title, "tl": latinize(canonical_title), "id": final_id})
        return final_id

    # Materialize the destination edition row, inheriting the release group.
    db.execute(text("""
        INSERT INTO albums (id, title, title_latin, release_year, musicbrainz_id, mb_match_confidence)
        SELECT :nid, :t, :tl, a.release_year, a.musicbrainz_id, a.mb_match_confidence
        FROM albums a WHERE a.id = :a
        ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, title_latin = EXCLUDED.title_latin
    """), {"nid": new_id, "t": canonical_title, "tl": latinize(canonical_title), "a": src})
    db.execute(text("""
        INSERT INTO album_artists (album_id, artist_id, role, mbid)
        SELECT :nid, artist_id, role, mbid FROM album_artists WHERE album_id = :a
        ON CONFLICT DO NOTHING
    """), {"nid": new_id, "a": src})
    # Move the edition's variants onto the destination album, folding any that
    # would collide with an existing variant of it in the same directory.
    _merge_album_variants(db, new_id, variant_ids=vids, edition=edition)
    return new_id


# ─── Core normalization logic ─────────────────────────────────────────────

