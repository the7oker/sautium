#!/usr/bin/env python3
"""Sign a node's audio-analysis records and Worker-timestamp the batch.

Phase 1 of enrichment signing (docs/design/P2P-SYNC-INTEGRITY.md). A record is
signable when its LINKED analysis_sources row (registered at analysis time by
the scanner / stream enricher — never recomputed here) is signable material:

  - the node's own file (provider_id IS NULL) — ALL first-hand local analysis
    signs (the per-album signing_whitelist gate was dropped 2026-07-07: an
    unsigned network breaks integrity testing and the sync verify chain;
    selective privacy policy is off), or
  - a stream (provider_id = the provider's manifest id) — tier 3: a streamed
    source signs against the STREAM's fingerprint, claiming no possession of
    any local rip. Until 2026-09-02 only a lossless external-provider fetch
    qualified (the PCM hash of the day varied per decode of a lossy master);
    lossy streams sign too now — the analysis loses nothing measurable at
    lossy rates, the lossless provider ships outside the distribution so
    YouTube is the only stream most nodes ever analyse, and a network where
    none of that signs carries nothing. The seal binds the author's OWN
    decode; is_lossless rides in the provenance so a peer can still rank
    sources.

Each unsigned CLAP segment (via its embeddings row), audio_features row and
track_instruments row is author-signed against that source's content-address,
each in its kind's record format (record_sig: segment v3, features v4,
instruments v1); all new signatures batch into one Merkle tree and the Worker
timestamps the root. Authorship priority =
the Worker date. Records not yet linked to a source are skipped, not hashed
lazily — the link is the statement of WHAT was analyzed, and only the analysis
pass itself can make it.

Two stages, each incremental & idempotent (2026-09-06):

  sign()  — author-signs every record whose signature IS NULL. Local and
            instant; the row is final the moment it commits.
  stamp() — one Merkle batch over everything signed but not yet stamped,
            one Worker timestamp, proofs + root written back. The only
            stage on the network, so the only one that can fail — and a
            failure loses nothing, the signatures wait for the next call.

They used to be one atomic step, which coupled a free local operation to a
rate-limited remote one: a Worker 429 threw the whole batch away, and the
Worker round trip sat inside the window in which a canon pass could move
rows from under the batch (52 segments, 2026-08-25). The backend never calls
either directly — backend/notary.py owns them: it signs on every producer's
wake and stamps on its own cadence.

Witness records (p2p_witness, desktop/p2p/witness.py) seal here too, on their
own terms: sign_witness() signs them and nothing else — a sighting is a
wake of its own, and it must not cost the catalogue scans sign() runs — and
they ride the next stamp made for analysis, alone only when the notary
says their backstop is due (stamp(witness_only=True)). Their stamp is
COPIED into the row: an identity-rule migration empties signing_batches,
and a witness row must outlive it. A batch is capped at
MAX_RECORDS_PER_BATCH: every pending record, its Merkle proof and the JSON of
that proof sit in memory until the batch commits, and a full re-seal after an
identity migration (930k records on the master, 2026-08-25) took the whole
VM down with them. A backlog beyond the cap simply takes several calls —
`--until-done` loops them.

    docker exec -u agent sautium-backend python /app/sign_audio.py [--stage sign|stamp|both] [--limit N] [--dry-run] [--until-done]
"""

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from collections import namedtuple
from datetime import timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2
import psycopg2.extras

import birth_authority
import record_sig as rs
from config import settings
from credits import CREDITS_LOCK_KEY
from desktop import tls_trust
from desktop.p2p import sync_queries, witness
from p2p_identity import load_signing_key
from record_sig import FEATURE_ORDER, canonical_features_blob, canonical_instruments_blob

logger = logging.getLogger("sign_audio")

WORKER_URL = "https://sautium-verify.sautium.workers.dev"

# Records per batch (audio + enrichment). ~1 GB peak at this size.
MAX_RECORDS_PER_BATCH = 250_000

# A record signs only when its linked source is first-hand — own file or
# stream alike (imported sources arrived over sync — signing analysis this
# node never computed would be authorship theft in reverse).
_SIGNABLE_SRC = "(NOT src.imported)"


def _pubkey_hex(key) -> str:
    from cryptography.hazmat.primitives import serialization
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw).hex()


def _vector_bytes(text: str) -> bytes:
    """pgvector text → the canonical float32-LE bytes vector_hash covers."""
    return rs.vector_to_bytes([float(x) for x in text.strip("[]").split(",")])


# The /timestamp request carries the node's identity (Ф20): the Worker prices
# stamps per identity from its birth ledger and answers with `not_before`,
# the earliest moment it wants this node's next stamp. The request signature
# reveals nothing new — root↔author is public in every peer's signing_batches.
STAMP_REQUEST_VERSION = 1
STAMP_MAX_ROOTS = 100

# What stamp() hands the notary: records stamped, the Worker's pace advice
# (epoch seconds, None when the Worker gave none), and the seen_at of the
# oldest witness row still waiting for its stamp (None when none waits) —
# what the notary arms its witness backstop from.
StampResult = namedtuple("StampResult", "stamped not_before witness_waiting")
# What sign() hands its callers: the records it signed (the UPDATEs' row
# counts — a record changed between its read and its write is left for the
# next pass) and the records it tried, which the cap reads: a pass that
# tried the cap leaves more waiting, whatever it could write.
SignResult = namedtuple("SignResult", "signed tried")


class NotaryThrottled(Exception):
    """The Worker answered 429 — the address brake, or (once armed) this
    identity's budget. `retry_after` is the Worker's Retry-After in seconds
    when it sent one, else None."""

    def __init__(self, retry_after=None):
        super().__init__("Worker throttled the timestamp request")
        self.retry_after = retry_after


class BatchRootClash(Exception):
    """A batch's root is already in signing_batches under another author.
    A leaf is the hash of an author's signature, so a root is one author's:
    another author on it means a stored row names the wrong one — a record
    holding a seal its author_pubkey did not make, or a peer's batch row
    imported under another author than its records'. Raised once every
    other author's batch has stamped, with what they stamped in `result`."""

    def __init__(self, clashes: list, result):
        super().__init__("; ".join(f"batch root {root} of {author}'s records is held under {held}"
                                   for root, author, held in clashes))
        self.clashes = clashes
        self.result = result


def _timestamp_roots(roots: list, key, author: str) -> dict:
    """POST the roots to the Worker under this node's signature. Returns the
    response body: {stamps: [{root, date, ip_hash, sig, authority}], v,
    not_before}."""
    ts = int(time.time())
    message = (f"sautium-timestamp-request:v{STAMP_REQUEST_VERSION}:{ts}:"
               + ",".join(roots)).encode("utf-8")
    body = {"roots": roots, "pubkey": author, "ts": ts,
            "signature": rs.sign(message, key)}
    req = urllib.request.Request(
        f"{WORKER_URL}/timestamp", method="POST",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Sautium/1.0"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30,
                                                 context=tls_trust.context()).read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            retry = e.headers.get("Retry-After")
            raise NotaryThrottled(int(retry) if retry and retry.isdigit() else None) from e
        raise


def _timestamp_root(root: str, key, author: str) -> dict:
    """One batch root → its stamp, with the response's policy fields folded
    in (v, not_before)."""
    out = _timestamp_roots([root], key, author)
    stamp_ = dict(out["stamps"][0])
    stamp_["v"] = out.get("v", rs.TIMESTAMP_VERSION)
    stamp_["not_before"] = out.get("not_before")
    return stamp_


def connect():
    conn = psycopg2.connect(settings.database_url)
    conn.cursor_factory = psycopg2.extras.RealDictCursor
    return conn


# A grid off its declaration's windows is refused by every import gate: its
# seal would bind a material the vectors were not cut from. Never sealed —
# db_migrate's off_grid_v1 re-points or drops the ones a node holds.
_OFF_GRID = sync_queries.off_grid_sql("e", "src")


def _pending_tracks(cur) -> list:
    """Tracks with an unsigned analysis row under a first-hand signable
    source. Driven from the unsigned rows (partial indexes), not from the
    tens of thousands of signable tracks — this runs on every wake."""
    cur.execute(f"""
        SELECT DISTINCT e.track_id::text AS tid
          FROM embedding_segments s
          JOIN embeddings e         ON e.id = s.embedding_id
          JOIN analysis_sources src ON src.id = e.analysis_source_id
         WHERE s.signature IS NULL AND {_SIGNABLE_SRC} AND NOT {_OFF_GRID}
        UNION
        SELECT a.track_id::text
          FROM audio_features a
          JOIN analysis_sources src ON src.id = a.analysis_source_id
         WHERE a.signature IS NULL AND {_SIGNABLE_SRC}
        UNION
        SELECT i.track_id::text
          FROM track_instruments i
          JOIN analysis_sources src ON src.id = i.analysis_source_id
         WHERE i.signature IS NULL AND {_SIGNABLE_SRC}""")
    return [r["tid"] for r in cur.fetchall()]


# The canon layer joins the SAME batch as the audio records: one Merkle root,
# one Worker timestamp, one round trip. The rows are cheap to sign and there
# is no reason to pay for a second notarisation.
#
# Only NOT imported rows. A signature here says "my canon held this" —
# signing a row a peer sent us would restate their observation as our own, and
# the network would lose the one thing these signatures are for.
#
# The Last.fm-fetched tables (bios, tags, similars, track stats, genre
# descriptions) were signed here until 2026-09-19; they are node-local now
# (migration 019, no seal columns) — nothing Last.fm answered goes on the wire.
_ENRICHMENT_SOURCES = {
    # Carry v3 — the album layer. Only what stands on this node's OWN
    # signable analysis signs (_SIGNABLE_SRC: a local rip or a first-hand
    # stream): the ~3M MB-minted phantom tracklist rows nobody analyzed are
    # derived from the dump, not observed, and attesting them would sign a
    # copy of MusicBrainz. The gate used to be an owned FILE, which left every
    # stream-analyzed phantom's tracklist row unsealed — and the carry offer
    # reads exactly these seals, so first-hand analysis of 1659 phantoms never
    # left the node (2026-08-25). RG-anchored albums only — an unanchored
    # album is exactly the non-canon residue the snapshot must not carry.
    "album": ("""
        SELECT al.id, al.xmin::text AS read_as, al.id::text AS entity, '' AS source,
               al.created_at AS fetched_at,
               al.musicbrainz_id::text AS rg_mbid, al.title,
               al.release_year,
               al.mb_match_confidence::text AS confidence
        FROM albums al
        WHERE al.signature IS NULL AND NOT al.imported
          AND al.musicbrainz_id IS NOT NULL
          AND EXISTS (SELECT 1 FROM album_tracks at2
                       WHERE at2.album_id = al.id AND {track_pred})""",
        "albums"),
    "album_track": ("""
        SELECT at2.id, at2.xmin::text AS read_as, at2.track_id::text AS entity, '' AS source,
               at2.created_at AS fetched_at,
               at2.album_id::text AS album_uuid, at2.disc, at2.position,
               at2.length_ms, at2.recording_mbid::text AS recording_mbid
        FROM album_tracks at2
        WHERE at2.signature IS NULL AND NOT at2.imported
          AND {track_pred}""", "album_tracks"),
    "track_mbid": ("""
        SELECT tm.recording_mbid AS id, tm.xmin::text AS read_as, tm.track_id::text AS entity,
               '' AS source, tm.created_at AS fetched_at,
               tm.recording_mbid::text AS recording_mbid,
               tm.confidence::text AS confidence, tm.matcher_version
        FROM track_mbids tm
        WHERE tm.signature IS NULL AND NOT tm.imported""", "track_mbids"),
}

# The album layer's track predicate: whose tracklist rows (and the albums
# above them) are candidates. Full = every first-hand analyzed track — walks
# the 3.5 M-row phantom tracklist layer (~1 s), needed only when structure
# moved (a canon pass shed seals, a reconcile minted tracklists under
# already-signed tracks). Scoped = the tracks this pass signed — the wakes
# that only produced analysis.
_TRACK_PRED_FULL = f"""EXISTS (SELECT 1 FROM analysis_sources src
                              WHERE src.track_id = at2.track_id
                                AND {_SIGNABLE_SRC})"""
_TRACK_PRED_SCOPED = "at2.track_id = ANY(%(tids)s::uuid[])"
_ALBUM_LAYER = ("album", "album_track")

# UPDATE-phase PK column and cast per table; everything not listed uses the
# SERIAL `id`. track_mbids is keyed by the MBID itself.
_TABLE_PK = {"track_mbids": ("recording_mbid", "uuid"),
             "albums": ("id", "uuid"),
             "album_tracks": ("id", "bigint")}

# The entity uuid each seal's payload binds, as a predicate on the row being
# signed. A canon pass (artist split, merge, re-key) can move a row to
# another uuid between the SELECT and the UPDATE; the guard triggers cannot
# catch a signature that arrives AFTER the change, so the UPDATE asserts what
# was signed and skips rows that moved — they stay unsigned and the next pass
# signs them under their new uuid. The window used to hold a Worker round
# trip (52 segments of tracks split mid-batch verified invalid, 2026-08-25);
# signing no longer waits on the network, so it is the seconds of one pass.
# The UPDATE asserts the row version read too (xmin, since 2026-11-11): a
# save between the SELECT and the UPDATE — another link, another value, a
# canon pass's new title — is just as invisible to the guards, and the record
# stays unsigned for the next pass, which signs it as it is.
_TABLE_ENTITY = {"embedding_segments": None,       # via embeddings.track_id, see below
                 "audio_features": "track_id", "track_instruments": "track_id",
                 "album_tracks": "track_id", "track_mbids": "track_id",
                 "albums": "id"}


def _materialize_owned_tracklists(cur) -> list:
    """album_tracks rows for owned tracks, from their files' tags.

    The owned layer lives in albums → album_variants → media_files, so most
    owned tracks have no album_tracks row at all — that junction was built
    for PHANTOM tracklists. The carry snapshot needs one sealed tracklist
    shape for both, and the file's own tags (disc, track number, duration,
    recording mbid) are this node's first-hand observation of it. Every
    tagged file counts, not only the analysis source (the 2026-09-03
    change): an album's tracklist is a property of its files, not of which
    copy the GPU happened to read — with the source-only rule a rip whose
    tracks were analysed from a best-of or a box set had no tracklist at
    all (922 of 3 747 owned albums on the reference library). Idempotent
    and incremental: a row already claiming a place keeps it (an MB-minted
    one outranks a re-derivation). Tracks with no tag number are skipped,
    not invented — a made-up position is not an observation. Runs before
    every signing pass, so a fresh scan's rows are sealed by the same pass
    that notices them; returns the track ids of the rows it wrote so a
    scoped pass seals them too. Phantom rows need no materializing — the MB
    mint wrote them — they seal once the track carries signable analysis.

    Its rows say whose they are (`source = 'tag'`, this function the only
    writer of it): the removal of a copy takes the slots its files alone
    held (scanner.drop_tag_slots), a slot MusicBrainz wrote stays.

    Two things hold together (B-299): every tagged file's track keeps a row
    of its album — the carry pushes only a track with a sealed slot — and a
    disc MusicBrainz numbers whole (_numbered_discs) keeps that numbering
    whole, as the seed exports it. On such a disc the copy's rows are laid
    past MusicBrainz's last place and the rows that follow it there, in the
    copy's order, each at the next place no other row holds — a bonus
    track, a take MusicBrainz lacks, a pregap, whatever number the copy
    gives it — and laid again when a row before them goes; a place is no
    identity (a track's is its occurrence, read off its files), so this
    renumbering changes no id. A row of the copy's goes only where its
    track holds MusicBrainz's place on such a disc (the copy's second place
    of it: canon.occurrence.slots_onto_copies), a pick's too; a row another
    node laid past the last, which arrives as MusicBrainz's, is no such
    place, and the copy's row of its track stands beside it. Any row on
    such a disc keeps its track a row: a file whose track holds one, the
    seed's own laid there included, gets no second. Every other
    disc is the copy's numbering: a file's row at its own place, beside
    another edition's leftover slots — a leftover slot's track at its
    file's place too — and a file whose place another track holds is laid
    past the disc's last place rather than left without a row.

    One pass in SQL over the session's tables, each emptied at the pass's
    start: the discs MusicBrainz numbers (`copy_numbered`), the files with
    no row that keeps their track (`copy_files`, the one read of every file
    against the slots), the rows to lay (`copy_laid`); only a pass that
    moves a row writes one. Its caller runs it in a transaction of its own
    under the derives' lock and commits it before reading anything to sign
    (sign): the lock is what keeps a removal of files or an import of
    tracklists from judging between its read and its write."""
    _numbered_discs(cur)
    numbered = "(SELECT album_id, disc FROM copy_numbered)"
    # MusicBrainz's place on a disc it numbers, which alone takes the
    # node's own row of its track: an `mb` slot up to MusicBrainz's last
    # (none lies before the disc's first); past it, only a slot this node
    # wrote itself (its mint) — an imported one there is a row another node
    # laid (a row's source does not travel), and an imported record never
    # takes the place of this node's own.
    mb_place = ("({s}.source = 'mb' AND ({s}.album_id, {s}.disc) IN " + numbered
                + " AND (NOT {s}.imported OR {s}.position <= (SELECT n.last FROM copy_numbered n"
                + " WHERE n.album_id = {s}.album_id AND n.disc = {s}.disc)))")
    # The rows that hold their places through a lay: all but this node's
    # own on a disc MusicBrainz numbers, which are laid again
    staying = "NOT ({s}.source = 'tag' AND NOT {s}.imported AND ({s}.album_id, {s}.disc) IN " + numbered + ")"
    cur.execute(f"""
        DELETE FROM album_tracks t
         WHERE t.album_id IN (SELECT album_id FROM copy_numbered)
           AND t.source = 'tag' AND NOT t.imported
           AND EXISTS (SELECT 1 FROM album_tracks m
                        WHERE m.album_id = t.album_id AND m.track_id = t.track_id
                          AND {mb_place.format(s='m')})""")
    # The tagged files whose track holds no row of the album that keeps it
    # (the node's own, or any row on a disc MusicBrainz numbers — a row
    # another node laid past the last keeps the track it holds: a second
    # row would stand beside it for good): the one read of every file
    # against the slots; what follows reads these alone.
    cur.execute("""CREATE TEMP TABLE IF NOT EXISTS copy_files (
                       album_id uuid NOT NULL, track_id uuid NOT NULL, disc int NOT NULL, position int NOT NULL,
                       recording_mbid uuid, length_ms int, numbered boolean NOT NULL)""")
    cur.execute("TRUNCATE copy_files")
    # By album (LATERAL): an album's slots by its key, never the slots of
    # every album the planner may choose to scan for a few thousand.
    cur.execute(f"""
        INSERT INTO copy_files
        SELECT o.album_id, mf.track_id, coalesce(mf.disc_number, 1), mf.track_number, mf.recording_mbid,
               (mf.duration_seconds * 1000)::int, (o.album_id, coalesce(mf.disc_number, 1)) IN {numbered}
          FROM (SELECT DISTINCT album_id FROM album_variants) o
         CROSS JOIN LATERAL (
               SELECT coalesce(array_agg(x.track_id) FILTER (
                                   WHERE x.source = 'tag' OR (x.album_id, x.disc) IN {numbered}), '{{}}') AS kept
                 FROM album_tracks x WHERE x.album_id = o.album_id) k
          JOIN album_variants av ON av.album_id = o.album_id
          JOIN media_files mf ON mf.album_variant_id = av.id
         WHERE mf.track_number IS NOT NULL AND mf.track_id <> ALL(k.kept)""")
    cur.execute("ANALYZE copy_files")
    cur.execute("""
        INSERT INTO album_tracks
            (album_id, track_id, disc, position, recording_mbid, length_ms, source)
        SELECT album_id, track_id, disc, position, recording_mbid, length_ms, 'tag'
          FROM copy_files WHERE NOT numbered
        ON CONFLICT (album_id, disc, position) DO NOTHING
        RETURNING track_id::text""")
    written = [r["track_id"] for r in cur.fetchall()]
    # What is laid past a disc's last place: on a numbered disc the node's
    # own rows and every file's track that holds no row there,
    # after MusicBrainz's last and the run of rows that follows it; on
    # another, a file's track whose place another track took and that holds
    # no row of the album, after the disc's last row. Each takes the next
    # place no staying row holds, in the copy's order (its track's first
    # file's number). A row moves by its delete and a new row: a place
    # another moving row leaves can be the one this row takes.
    cur.execute("""CREATE TEMP TABLE IF NOT EXISTS copy_laid (
                       row_id bigint, album_id uuid NOT NULL, disc int NOT NULL, track_id uuid NOT NULL,
                       place int NOT NULL, recording_mbid uuid, length_ms int)""")
    cur.execute("TRUNCATE copy_laid")
    cur.execute(f"""
        WITH lay AS (
            SELECT t.album_id, t.disc, t.track_id, t.id AS row_id, t.position AS now,
                   coalesce((SELECT min(mf.track_number) FROM media_files mf
                               JOIN album_variants av ON av.id = mf.album_variant_id
                              WHERE av.album_id = t.album_id AND mf.track_id = t.track_id
                                AND coalesce(mf.disc_number, 1) = t.disc), t.position) AS copy_at,
                   t.recording_mbid, t.length_ms
              FROM album_tracks t JOIN copy_numbered n ON n.album_id = t.album_id AND n.disc = t.disc
             WHERE t.source = 'tag' AND NOT t.imported
            UNION ALL
            (SELECT DISTINCT ON (f.album_id, f.track_id) f.album_id, f.disc, f.track_id, NULL, NULL,
                    f.position, f.recording_mbid, f.length_ms
               FROM copy_files f
              WHERE NOT EXISTS (SELECT 1 FROM album_tracks x
                                 WHERE x.album_id = f.album_id AND x.track_id = f.track_id
                                   AND (x.source = 'tag' OR (x.album_id, x.disc) IN {numbered}
                                        OR NOT f.numbered))
              ORDER BY f.album_id, f.track_id, f.disc, f.position)),
        top AS (
            SELECT k.album_id, k.disc, k.n, coalesce(
                     (SELECT min(p) - 1 FROM copy_numbered n
                       CROSS JOIN generate_series(n.last + 1, n.last + 1 + (
                                 SELECT count(*) FROM album_tracks x
                                  WHERE x.album_id = n.album_id AND x.disc = n.disc AND x.position > n.last)) p
                       WHERE n.album_id = k.album_id AND n.disc = k.disc
                         AND NOT EXISTS (SELECT 1 FROM album_tracks x
                                          WHERE x.album_id = k.album_id AND x.disc = k.disc
                                            AND x.position = p AND {staying.format(s='x')})),
                     (SELECT max(x.position) FROM album_tracks x
                       WHERE x.album_id = k.album_id AND x.disc = k.disc), 0) AS top
              FROM (SELECT album_id, disc, count(*) AS n FROM lay GROUP BY 1, 2) k),
        free AS (
            SELECT t.album_id, t.disc, p AS place,
                   row_number() OVER (PARTITION BY t.album_id, t.disc ORDER BY p) AS k
              FROM top t
             CROSS JOIN generate_series(t.top + 1, t.top + t.n
                        + (SELECT count(*) FROM album_tracks x
                            WHERE x.album_id = t.album_id AND x.disc = t.disc AND x.position > t.top)) p
             WHERE NOT EXISTS (SELECT 1 FROM album_tracks x
                                WHERE x.album_id = t.album_id AND x.disc = t.disc
                                  AND x.position = p AND {staying.format(s='x')})),
        placed AS (
            SELECT l.*, row_number() OVER (
                       PARTITION BY l.album_id, l.disc ORDER BY l.copy_at, l.track_id, l.now) AS k
              FROM lay l)
        INSERT INTO copy_laid (row_id, album_id, disc, track_id, place, recording_mbid, length_ms)
        SELECT l.row_id, l.album_id, l.disc, l.track_id, f.place, l.recording_mbid, l.length_ms
          FROM placed l JOIN free f ON f.album_id = l.album_id AND f.disc = l.disc AND f.k = l.k
         WHERE l.now IS DISTINCT FROM f.place""")
    if cur.rowcount:
        cur.execute("DELETE FROM album_tracks a USING copy_laid l WHERE a.id = l.row_id")
        cur.execute("""
            INSERT INTO album_tracks
                (album_id, track_id, disc, position, recording_mbid, length_ms, source)
            SELECT album_id, track_id, disc, place, recording_mbid, length_ms, 'tag' FROM copy_laid
            ON CONFLICT (album_id, disc, position) DO NOTHING
            RETURNING track_id::text""")
        written += [r["track_id"] for r in cur.fetchall()]
    return written


def _numbered_discs(cur) -> None:
    """Into the session's `copy_numbered`, emptied first: each owned
    album's disc MusicBrainz's slots number whole, one numbering with no
    hole from the disc's first place (a pregap's 0 or 1, or the place
    after the disc before's last where the tracklist numbers on across
    discs), with MusicBrainz's last place (`last`). Where the node holds
    MusicBrainz's media of the album's group at that disc that share a
    recording with the slots (a dump node's catalogue, a slice node's
    release answers), by MusicBrainz's track count: the slots hold every
    place of the medium they hold most recordings of, from the first (a
    slot's recording can be another release's since its mint: what it
    holds is the place), and the medium's last is the last (of two media
    that share as many, the shorter's). Slots past it leave the disc whole:
    a data track's (both mints write one; the medium's count is its
    audio's), and the rows another node laid past it there (an `mb` slot
    here: the source of a row does not travel, the seed's and the carry's
    arrive as MusicBrainz's). Where it holds none, by their places — every
    place from the first to the last, which is MusicBrainz's. Another
    edition's leftover slots are a part — fewer than the medium's tracks,
    or not from the disc's first place — whatever lies past. A recording
    is read as canon.occurrence reads its sameness: a slot minted under an
    MBID MusicBrainz has since merged is the recording it was merged into.
    Read either way wrongly, a disc costs its copy's rows their order,
    never a row (_materialize_owned_tracklists)."""
    import mb_answers
    if mb_answers.required():
        forwarded = """coalesce((SELECT w.target FROM mbws_answers w WHERE w.kind = 'recording'
                                     AND w.mbid = {r} AND w.status = 'forwarded'), {r})::text"""
        media = f"""SELECT t.release::text AS release, {forwarded.format(r="t.recording")} AS recording
                      FROM mbws_releases rl JOIN mbws_tracks t ON t.release = rl.mbid
                     WHERE rl.release_group = d.grp AND t.disc = d.disc AND NOT t.is_data"""
        recording = forwarded.format(r="x.recording_mbid")
    else:
        media = """SELECT md.release::text AS release, mt.recording::text AS recording
                     FROM mb_release_group g JOIN mb_release rl ON rl.release_group = g.id
                     JOIN mb_medium md ON md.release = rl.id JOIN mb_track mt ON mt.medium = md.id
                    WHERE g.gid = d.grp AND md.position = d.disc
                      AND NOT coalesce(mt.is_data_track, false)"""
        recording = """coalesce((SELECT r.id FROM mb_recording r WHERE r.gid = x.recording_mbid),
                                 (SELECT y.new_id FROM mb_recording_gid_redirect y
                                   WHERE y.gid = x.recording_mbid))::text"""
    cur.execute("""CREATE TEMP TABLE IF NOT EXISTS copy_numbered (
                       album_id uuid NOT NULL, disc int NOT NULL, last int NOT NULL,
                       PRIMARY KEY (album_id, disc))""")
    cur.execute("TRUNCATE copy_numbered")
    # Each owned album's slots, and each disc's media of its group, are read
    # by their keys (LATERAL): no estimate turns the read of a few hundred
    # discs into a scan of the catalogue's tracks.
    cur.execute(f"""
        WITH s AS MATERIALIZED (
            SELECT o.album_id, a.musicbrainz_id AS grp, k.*
              FROM (SELECT DISTINCT album_id FROM album_variants) o
              JOIN albums a ON a.id = o.album_id
             CROSS JOIN LATERAL (
                   SELECT x.disc, min(x.position) AS lo, max(x.position) AS hi, count(*) AS n,
                          coalesce(array_agg({recording}) FILTER (WHERE x.recording_mbid IS NOT NULL),
                                   '{{}}') AS recs
                     FROM album_tracks x
                    WHERE x.album_id = o.album_id AND x.source = 'mb'
                    GROUP BY x.disc) k),
        fit AS (
            SELECT d.album_id, d.disc, e.tracks, e.shared FROM s d
             CROSS JOIN LATERAL (
                   SELECT m.n AS tracks, (SELECT count(*) FROM unnest(d.recs) r WHERE r = ANY(m.recs)) AS shared
                     FROM (SELECT count(*) AS n, array_agg(t.recording) AS recs
                             FROM ({media}) t GROUP BY t.release) m
                    WHERE m.recs && d.recs) e),
        best AS (SELECT album_id, disc, tracks FROM (
                    SELECT f.*, rank() OVER (PARTITION BY f.album_id, f.disc ORDER BY f.shared DESC) AS k
                      FROM fit f) r WHERE k = 1),
        exact AS (
            SELECT b.album_id, b.disc, min(b.tracks) AS tracks
              FROM best b JOIN s d ON d.album_id = b.album_id AND d.disc = b.disc
             WHERE b.tracks <= d.n
               AND (SELECT count(*) FROM album_tracks x
                     WHERE x.album_id = d.album_id AND x.disc = d.disc AND x.source = 'mb'
                       AND x.position BETWEEN d.lo AND d.lo + b.tracks - 1) = b.tracks
             GROUP BY 1, 2),
        whole AS (
            SELECT d.album_id, d.disc, d.lo, d.hi,
                   CASE WHEN e.tracks IS NOT NULL THEN d.lo + e.tracks - 1
                        WHEN h.album_id IS NULL AND d.n = d.hi - d.lo + 1 THEN d.hi END AS last
              FROM s d
              LEFT JOIN exact e ON e.album_id = d.album_id AND e.disc = d.disc
              LEFT JOIN (SELECT DISTINCT album_id, disc FROM fit) h ON h.album_id = d.album_id AND h.disc = d.disc),
        chained AS (
            SELECT w.*, CASE WHEN lag(w.disc) OVER v = w.disc - 1
                             THEN coalesce(lag(w.last) OVER v, lag(w.hi) OVER v) END AS prev_last
              FROM whole w WINDOW v AS (PARTITION BY w.album_id ORDER BY w.disc))
        INSERT INTO copy_numbered (album_id, disc, last)
        SELECT album_id, disc, last FROM chained
         WHERE last IS NOT NULL AND (lo <= 1 OR lo = prev_last + 1)""")
    cur.execute("ANALYZE copy_numbered")


def _collect_enrichment(cur, author, key, pending, chunk=20000,
                        budget=None, track_ids=None) -> int:
    """Append signed enrichment records to `pending`, at most `budget` of
    them (None = all). The album layer is scoped to `track_ids` when given
    (None = full scan; an empty list = nothing to seal there). Returns how
    many."""
    added = 0
    for kind, (sql, table) in _ENRICHMENT_SOURCES.items():
        if budget is not None and added >= budget:
            break
        params = None
        if kind in _ALBUM_LAYER:
            if track_ids is None:
                sql = sql.format(track_pred=_TRACK_PRED_FULL)
            elif not track_ids:
                continue
            else:
                sql = sql.format(track_pred=_TRACK_PRED_SCOPED)
                params = {"tids": track_ids}
        cur.execute(sql, params)
        while True:
            rows = cur.fetchmany(chunk)
            if not rows:
                break
            for r in rows:
                if budget is not None and added >= budget:
                    break
                content = rs.blake2b_hex(rs.canonical_enrichment_blob(kind, r))
                payload = rs.enrichment_payload(author, kind, r["entity"],
                                                r["source"], content,
                                                r["fetched_at"])
                pending.append((table, r["id"], rs.sign(payload, key), r["entity"],
                                r["read_as"]))
                added += 1
            if budget is not None and added >= budget:
                break
    return added


def _signer():
    """(key, author pubkey hex), or None for a node without an identity —
    sealing is skipped there, never fatal to the caller."""
    key = load_signing_key(settings)
    if key is None:
        logger.info("no signing identity (no account yet, or its key not made) — "
                    "sealing skipped")
        return None
    return key, _pubkey_hex(key)


def _sign_witness(conn, key, author: str, dry_run=False,
                  max_records=MAX_RECORDS_PER_BATCH) -> int:
    cur = conn.cursor()
    # Only the statement versions this code can make: a row of a newer one
    # (merged from a newer node) waits for code that knows it, and never
    # stops the rest from being signed.
    cur.execute("""SELECT id, witness_v, subject, cert_sig, channel, via, seen_at
                     FROM p2p_witness WHERE signature IS NULL AND witness_v = ANY(%(known)s)
                    ORDER BY id"""
                + (f" LIMIT {int(max_records)}" if max_records else ""),
                {"known": sorted(witness.STATEMENTS)})
    rows = cur.fetchall()
    if dry_run or not rows:
        conn.rollback()
        return len(rows)
    signed = [(r["id"], author, rs.sign(witness.statement(r, author), key)) for r in rows]
    # Signed once: a row another signer reached first (the rotation's drain
    # beside the notary) is left as that signer made it.
    psycopg2.extras.execute_values(
        cur,
        """UPDATE p2p_witness AS t SET author_pubkey = v.author, signature = v.sig
             FROM (VALUES %s) AS v(id, author, sig)
            WHERE t.id = v.id AND t.signature IS NULL""",
        signed, template="(%s::bigint, %s, %s)", page_size=500)
    conn.commit()
    logger.info("signed %d witness record(s)", len(signed))
    return len(signed)


def sign_witness(conn, dry_run=False, max_records=MAX_RECORDS_PER_BATCH) -> int:
    """Stage 1 for witness records alone (desktop/p2p/witness.py): sign every
    unsigned p2p_witness row with the node's key, and do nothing else — no
    tracklist materialization, no catalogue scan. What a witness wake runs,
    and what an identity rotation runs first, so the key that saw a sighting
    is the key that signs it. Returns the rows signed; a call that fills the
    cap means more are waiting."""
    signer = _signer()
    if signer is None:
        return 0
    key, author = signer
    return _sign_witness(conn, key, author, dry_run=dry_run, max_records=max_records)


def sign(conn, full=False, limit=None, dry_run=False,
         max_records=MAX_RECORDS_PER_BATCH) -> SignResult:
    """Stage 1 — author-sign every record that became signable. Local and
    instant: no Worker, no batch. Returns the records signed and the records
    tried (SignResult); a call that tried the cap means more are waiting, so
    loop until it tries fewer to drain a backlog.

    The analysis layer is found from its unsigned rows (cheap on every
    wake); the album layer above it is scoped to those tracks unless
    `full` — see _TRACK_PRED_FULL for when the end-to-end scan is due.
    Witness records sign first, in their own transaction (sign_witness)."""
    signer = _signer()
    if signer is None:
        return SignResult(0, 0)
    key, author = signer
    witnessed = _sign_witness(conn, key, author, dry_run=dry_run, max_records=max_records)
    cur = conn.cursor()

    # The copies' rows are read off their files and written in a short
    # transaction of their own under the derives' lock, committed before a
    # record is read to sign: a removal of files (scanner._prune_files and
    # its drop_tag_slots, under the same lock) judges between the two, never
    # between the read and the write — where it left a row for a file that
    # was gone (PI-NODE-2D's phantom built from tags), or swept the track a
    # row was about to name and failed the pass — and an import of
    # tracklists (seed_import, the lock before its first row) lands before
    # the read or after the write. Never held across the signing; a dry
    # run's rows roll back with it, nothing a removal misses.
    if not dry_run:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (CREDITS_LOCK_KEY,))
    minted = _materialize_owned_tracklists(cur)
    if not dry_run:
        conn.commit()
    if minted:
        logger.info("materialized %d owned tracklist row(s)", len(minted))

    track_ids = sorted(_pending_tracks(cur))
    if limit:
        track_ids = track_ids[:limit]
    if track_ids:
        logger.info("tracks with unsigned analysis: %d", len(track_ids))

    # pending: (table, pk, signature, entity uuid, the row version read)
    # across every table
    pending, capped = [], False
    for tid in track_ids:
        if max_records and len(pending) >= max_records:
            capped = True
            break
        params = {"tid": tid}

        cur.execute(f"""
            SELECT s.id, s.xmin::text AS read_as, s.segment_index, s.vector::text AS vec,
                   e.model_id::text AS model,
                   src.chromaprint, src.duration_seconds, src.grid_version
            FROM embedding_segments s
            JOIN embeddings e         ON e.id = s.embedding_id
            JOIN analysis_sources src ON src.id = e.analysis_source_id
            WHERE e.track_id = %(tid)s AND s.signature IS NULL
              AND {_SIGNABLE_SRC} AND NOT {_OFF_GRID}
            ORDER BY s.segment_index""", params)
        for seg in cur.fetchall():
            vh = rs.vector_hash(_vector_bytes(seg["vec"]))
            payload = rs.segment_payload(
                author, tid, seg["chromaprint"], seg["duration_seconds"],
                seg["model"], seg["segment_index"], vh,
                grid_version=seg["grid_version"])
            pending.append(("embedding_segments", seg["id"], rs.sign(payload, key), tid,
                            seg["read_as"]))

        cur.execute(f"""
            SELECT a.id, a.xmin::text AS read_as, a.analysis_version,
                   {', '.join(FEATURE_ORDER)}, src.chromaprint, src.duration_seconds
            FROM audio_features a
            JOIN analysis_sources src ON src.id = a.analysis_source_id
            WHERE a.track_id = %(tid)s AND a.signature IS NULL
              AND {_SIGNABLE_SRC}""", params)
        feat = cur.fetchone()
        if feat:
            fh = rs.blake2b_hex(canonical_features_blob(feat))
            payload = rs.features_payload(author, tid, feat["chromaprint"],
                                          feat["duration_seconds"],
                                          feat["analysis_version"], fh)
            pending.append(("audio_features", feat["id"], rs.sign(payload, key), tid,
                            feat["read_as"]))

        cur.execute(f"""
            SELECT i.id, i.xmin::text AS read_as, i.analysis_version, i.instruments,
                   src.chromaprint, src.duration_seconds
            FROM track_instruments i
            JOIN analysis_sources src ON src.id = i.analysis_source_id
            WHERE i.track_id = %(tid)s AND i.signature IS NULL
              AND {_SIGNABLE_SRC}""", params)
        inst = cur.fetchone()
        if inst:
            ih = rs.blake2b_hex(canonical_instruments_blob(inst["instruments"]))
            payload = rs.instruments_payload(author, tid, inst["chromaprint"],
                                             inst["duration_seconds"],
                                             inst["analysis_version"], ih)
            pending.append(("track_instruments", inst["id"], rs.sign(payload, key), tid,
                            inst["read_as"]))

    budget = max(0, max_records - len(pending)) if max_records else None
    scope = None if full else sorted(set(track_ids) | set(minted))
    enriched = _collect_enrichment(cur, author, key, pending, budget=budget,
                                   track_ids=scope)
    if enriched:
        logger.info("enrichment records to sign: %d", enriched)
    if max_records and len(pending) >= max_records:
        capped = True

    if dry_run:
        conn.rollback()
        logger.info("dry-run — %d record(s) would sign, nothing stored",
                    len(pending) + witnessed)
        return SignResult(0, len(pending) + witnessed)
    if not pending:
        conn.commit()
        return SignResult(witnessed, witnessed)

    # Grouped and batched: a statement per record was fine at audio scale and
    # is not at enrichment scale — the first unified pass signed 300k+ rows.
    by_table: dict = {}
    for table, pk, sig, entity, read_as in pending:
        by_table.setdefault(table, []).append((pk, author, sig, entity, read_as))
    total_signed = 0
    for table, rows in by_table.items():
        pk_col, pk_cast = _TABLE_PK.get(table, ("id", "int"))
        entity_col = _TABLE_ENTITY[table]
        # A record is sealed only as it was read: the version of its row
        # (xmin) is the one its values and its link's declaration were
        # signed from. A save that lands in between makes another version
        # the guard cannot shed a seal from, since the seal arrives after
        # it; that row stays unsigned for the next pass, which reads it as it
        # is. Optimistic: nothing is locked across the signing. A row this
        # pass made itself (a materialised tracklist row) reads the version
        # its own transaction wrote, and compares equal.
        if entity_col is None:
            entity_sql = ("FROM (VALUES %s) AS v(pk, author, sig, entity, read_as), "
                          "embeddings e "
                          "WHERE t.id = v.pk AND e.id = t.embedding_id "
                          "AND e.track_id = v.entity")
        else:
            entity_sql = ("FROM (VALUES %s) AS v(pk, author, sig, entity, read_as) "
                          f"WHERE t.{pk_col} = v.pk AND t.{entity_col} = v.entity")
        entity_sql += " AND t.xmin = v.read_as"
        signed = 0
        for i in range(0, len(rows), 500):
            page = rows[i:i + 500]
            psycopg2.extras.execute_values(
                cur,
                f"""UPDATE {table} AS t
                       SET author_pubkey = v.author, signature = v.sig
                    {entity_sql} AND t.signature IS NULL""",
                page,
                template=f"(%s::{pk_cast}, %s, %s, %s::uuid, %s::xid)",
                page_size=500,
            )
            signed += cur.rowcount
        if signed < len(rows):
            logger.warning("%d of %d %s rows changed or moved to another uuid while the "
                           "pass was open — left unsigned for the next pass",
                           len(rows) - signed, len(rows), table)
        logger.info("signed %d rows in %s", signed, table)
        total_signed += signed
    conn.commit()
    logger.info("signed %d of %d record(s) over %d track(s)", total_signed, len(pending),
                len(track_ids))
    if capped:
        logger.info("pass capped at %d records — run again to continue",
                    max_records)
    return SignResult(total_signed + witnessed, len(pending) + witnessed)


# Stage 2 finds "signed, awaiting stamp" by scan; the partial indexes of
# migration 011 make that O(pending) on the tables that are gigabytes.
# Witness rows last: under the cap, analysis goes first, and they are read
# only for the authors analysis brought (or all of them when the backstop
# allows them alone) — a quiet node's week of sightings is not read on every
# pass only to wait again.
_WITNESS_TABLE = "p2p_witness"
_STAMP_TABLES = ("embedding_segments", "audio_features", "track_instruments", "albums",
                 "album_tracks", "track_mbids", _WITNESS_TABLE)
_TABLE_PK[_WITNESS_TABLE] = ("id", "bigint")


def _held_stamp(cur, root: str):
    """The stamp signing_batches holds for `root`, in the Worker's own form
    (the date as the Worker writes it, whole seconds UTC — what
    verify_timestamp and verify_all read)."""
    cur.execute("""SELECT author_pubkey,
                          to_char(worker_date AT TIME ZONE 'UTC',
                                  'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS date,
                          ip_hash::text AS ip_hash, worker_sig AS sig, authority,
                          timestamp_version AS v
                     FROM signing_batches WHERE batch_root = %s""", (root,))
    return cur.fetchone()


def _stamp_holds(root: str, ts) -> bool:
    # A pre-v2 batch carries no ip_hash (it waits for --resign): it holds
    # nothing, and is stamped again.
    return (ts["ip_hash"] is not None
            and ts["authority"] in birth_authority.TRUSTED_AUTHORITIES
            and rs.verify_timestamp(root, ts["date"], ts["ip_hash"], ts["sig"],
                                    ts["authority"], int(ts["v"])))


def _oldest_waiting_witness(cur):
    cur.execute("""SELECT min(seen_at) AS at FROM p2p_witness
                    WHERE signature IS NOT NULL AND batch_root IS NULL""")
    return cur.fetchone()["at"]


def stamp(conn, dry_run=False, max_records=MAX_RECORDS_PER_BATCH,
          witness_only=False) -> StampResult:
    """Stage 2 — one Merkle batch over everything signed but not yet
    stamped, one Worker call, root + proofs written back. The only stage
    on the network, so the only one that can fail or be throttled
    (NotaryThrottled) — and failing loses nothing: the signatures stay and
    the next call finds them again. One batch per author key, so a rotated
    identity's leftovers stamp under their own author (the request itself
    is signed by the CURRENT key — the identity the Worker prices).

    Witness rows ride a batch that stamps analysis; a batch of witness rows
    alone is a Worker call of its own, made only when `witness_only` (the
    notary's backstop is due). A Worker that answers under an authority this
    node does not trust stamps nothing: the witness rows keep their copy of
    the stamp forever, and every peer would refuse the analysis seals.

    Each author's batch is a transaction of its own. A root this node holds
    already is that batch: no Worker call, its rows take the stored stamp
    (stamped again when it no longer verifies against the trusted
    authorities).
    A root held under another author stamps nothing of that author's and
    raises BatchRootClash once the other authors' batches have stamped.

    Returns the records stamped, the Worker's `not_before`, and the seen_at
    of the oldest witness row still waiting; a count that fills the cap
    means more are waiting."""
    signer = _signer()
    if signer is None:
        return StampResult(0, None, None)
    key, me = signer
    cur = conn.cursor()
    pending = []
    for table in _STAMP_TABLES:
        room = max_records - len(pending) if max_records else None
        if room is not None and room <= 0:
            break
        pk_col, _ = _TABLE_PK.get(table, ("id", "int"))
        where, params = "signature IS NOT NULL AND batch_root IS NULL", None
        if table == _WITNESS_TABLE and not witness_only:
            params = {"authors": sorted({r[2] for r in pending})}
            if not params["authors"]:
                break
            where += " AND author_pubkey = ANY(%(authors)s)"
        cur.execute(f"""SELECT {pk_col} AS pk, author_pubkey, signature
                          FROM {table} WHERE {where}
                         ORDER BY {pk_col}"""
                    + (f" LIMIT {int(room)}" if room is not None else ""), params)
        pending.extend((table, r["pk"], r["author_pubkey"], r["signature"])
                       for r in cur.fetchall())
    if not pending:
        waiting = _oldest_waiting_witness(cur)
        conn.rollback()
        return StampResult(0, None, waiting)

    by_author: dict = {}
    for rec in pending:
        by_author.setdefault(rec[2], []).append(rec)

    stamped, not_before, clashes = 0, None, []
    for author, recs in by_author.items():
        leaves = [rs.record_leaf(sig) for _, _, _, sig in recs]
        root, proofs = rs.merkle_tree(leaves)
        logger.info("batch: %d records by %s…, root %s",
                    len(recs), author[:8], root[:16])
        if dry_run:
            stamped += len(recs)
            continue

        # Ed25519 is deterministic: a record whose seal was shed and that
        # was signed again over the same content has the signature, the
        # leaf and — alone in its batch — the root the Worker once stamped.
        # That batch is this one; its rows take the stamp it holds (the
        # Worker would keep the root's first date anyway). Inserting it
        # again failed the pass whole, and no author's records stamped
        # behind it (the master, 2026-11-16).
        ts, welcome = _held_stamp(cur, root), None
        if ts is not None and ts["author_pubkey"] == author and _stamp_holds(root, ts):
            logger.info("batch %s is held already (stamped %s): its %d record(s) take "
                        "that stamp", root[:16], ts["date"], len(recs))
        elif ts is None or ts["author_pubkey"] == author:
            fresh = _timestamp_root(root, key, me)
            welcome = fresh.get("not_before")
            not_before = welcome or not_before
            if not _stamp_holds(root, fresh):
                conn.rollback()
                raise RuntimeError("Worker timestamp failed verification against the trusted "
                                   "authorities — aborting")
            # The row the table holds is the stamp every record of the root
            # names. A held stamp this node no longer trusts (an authority
            # retired since) takes the fresh one, as resign_timestamps would
            # — the Worker keeps the root's date; a root another stamper
            # (the CLI beside the notary) stored meanwhile is left as stored.
            conflict = ("""DO UPDATE SET worker_date = EXCLUDED.worker_date,
                                         ip_hash = EXCLUDED.ip_hash,
                                         worker_sig = EXCLUDED.worker_sig,
                                         authority = EXCLUDED.authority,
                                         timestamp_version = EXCLUDED.timestamp_version
                            WHERE signing_batches.author_pubkey = EXCLUDED.author_pubkey"""
                        if ts is not None else "DO NOTHING")
            cur.execute(f"""INSERT INTO signing_batches
                              (batch_root, author_pubkey, worker_date, ip_hash,
                               worker_sig, authority, timestamp_version)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (batch_root) {conflict}""",
                        (root, author, fresh["date"], fresh["ip_hash"], fresh["sig"],
                         fresh["authority"], int(fresh["v"])))
            ts = _held_stamp(cur, root)
        if ts["author_pubkey"] != author:
            # Only this author's batch waits: the others' are other
            # transactions, and none of them is wrong.
            conn.rollback()
            logger.error("batch root %s of %s's %d record(s) is held under author %s — "
                         "left unstamped", root, author, len(recs), ts["author_pubkey"])
            clashes.append((root, author, ts["author_pubkey"]))
            continue
        by_table: dict = {}
        for (table, pk, _, sig), proof in zip(recs, proofs):
            by_table.setdefault(table, []).append((pk, sig, root, json.dumps(proof)))
        for table, rows in by_table.items():
            pk_col, pk_cast = _TABLE_PK.get(table, ("id", "int"))
            done = 0
            for i in range(0, len(rows), 500):
                page = rows[i:i + 500]
                if table == _WITNESS_TABLE:
                    # The batch's stamp is copied into the row with its proof,
                    # once: signing_batches may come and go, the row stays.
                    psycopg2.extras.execute_values(
                        cur,
                        """UPDATE p2p_witness AS t
                              SET batch_root = v.root, merkle_proof = v.proof::jsonb,
                                  worker_date = v.date, worker_ip_hash = v.ip_hash,
                                  worker_sig = v.wsig, worker_authority = v.authority,
                                  timestamp_version = v.ver
                             FROM (VALUES %s) AS v(pk, sig, root, proof, date, ip_hash,
                                                   wsig, authority, ver)
                            WHERE t.id = v.pk AND t.signature = v.sig
                              AND t.batch_root IS NULL""",
                        [row + (ts["date"], ts["ip_hash"], ts["sig"], ts["authority"],
                                int(ts["v"])) for row in page],
                        template=("(%s::bigint, %s, %s, %s, %s::timestamptz, %s::uuid, "
                                  "%s, %s, %s::smallint)"),
                        page_size=500,
                    )
                    done += cur.rowcount
                    continue
                # The signature predicate is the seal: a row re-signed while
                # the batch was open holds a leaf this tree never had, so it
                # stays unstamped for the next batch instead of carrying a
                # proof that would never verify.
                psycopg2.extras.execute_values(
                    cur,
                    f"""UPDATE {table} AS t
                           SET batch_root = v.root, merkle_proof = v.proof::jsonb
                          FROM (VALUES %s) AS v(pk, sig, root, proof)
                         WHERE t.{pk_col} = v.pk AND t.signature = v.sig
                           AND t.batch_root IS NULL""",
                    page,
                    template=f"(%s::{pk_cast}, %s, %s, %s)",
                    page_size=500,
                )
                done += cur.rowcount
            if done < len(rows):
                logger.warning("%d of %d %s rows re-signed while the batch was "
                               "open — left for the next stamp",
                               len(rows) - done, len(rows), table)
            logger.info("stamped %d rows in %s", done, table)
        conn.commit()
        logger.info("stamped %d record(s) in batch %s @ %s (next stamp welcome %s)",
                    len(recs), root[:16], ts["date"],
                    "any time" if not welcome
                    else time.strftime("%H:%M:%SZ", time.gmtime(welcome)))
        stamped += len(recs)

    if dry_run:
        conn.rollback()
        logger.info("dry-run — %d record(s) would stamp, not timestamped or stored",
                    stamped)
        return StampResult(stamped, None, None)
    if max_records and len(pending) >= max_records:
        logger.info("batch capped at %d records — run again to continue",
                    max_records)
    waiting = _oldest_waiting_witness(cur)
    conn.rollback()
    result = StampResult(stamped, not_before, waiting)
    if clashes:
        raise BatchRootClash(clashes, result)
    return result


def run(stage="both", limit=None, dry_run=False, until_done=False,
        max_records=MAX_RECORDS_PER_BATCH) -> int:
    """The CLI shape: the stages back to back on one connection. The backend
    does not call this — backend/notary.py drives sign() and stamp() on the
    producers' wakes and its own stamp cadence. Returns records touched."""
    conn = connect()
    total = 0
    if stage in ("sign", "both"):
        while True:
            n = sign(conn, full=True, limit=limit, dry_run=dry_run,
                     max_records=max_records)
            total += n.signed
            if not until_done or dry_run or n.tried < max_records or not max_records:
                break
    if stage in ("stamp", "both"):
        while True:
            n = stamp(conn, dry_run=dry_run, max_records=max_records).stamped
            total += n
            if not until_done or dry_run or n < max_records or not max_records:
                break
    conn.close()
    return total


def verify_all() -> bool:
    """Re-verify the seal of every signed record against the stored content.

    For each signed segment / audio_features / track_instruments row it
    rebuilds the exact signed payload FROM the stored data — the content
    hashes are recomputed from the actual vector / feature / instrument
    values, so this also proves the stored data is what was sealed — then
    runs the full chain (author signature → Merkle inclusion
    → Worker timestamp by a trusted authority). A signed row whose provenance
    link is missing counts as INVALID: the seal asserts a content-address the
    row no longer carries. Witness records are checked the same way against
    their own copy of the stamp, and their certificate with it. Reports
    valid/invalid counts; returns True iff every seal holds. (This is the
    seal check; a --deep audit that re-fingerprints the file to confirm the
    address is a separate, heavier pass.)"""
    from birth_authority import TRUSTED_AUTHORITIES

    conn = psycopg2.connect(settings.database_url)
    conn.cursor_factory = psycopg2.extras.RealDictCursor
    cur = conn.cursor()

    cur.execute("SELECT batch_root, worker_date, ip_hash, worker_sig, authority, "
                "timestamp_version FROM signing_batches")
    batches = {
        b["batch_root"]: (
            b["worker_date"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            str(b["ip_hash"]), b["worker_sig"], b["authority"],
            int(b["timestamp_version"]))
        for b in cur.fetchall()
    }

    ok, bad, bad_samples = 0, 0, []

    def _seal_ok(payload, r):
        b = batches.get(r["batch_root"])
        return bool(b and rs.verify_seal(
            payload, r["signature"], r["author_pubkey"], r["merkle_proof"],
            r["batch_root"], b[0], b[1], b[2], b[3], TRUSTED_AUTHORITIES,
            worker_version=b[4]))

    # Server-side cursor: a signed library is hundreds of thousands of
    # segments, each row carrying a 512-float vector as text — fetchall()
    # here was an OOM kill waiting for the library to grow (it did: the tool
    # worked at 3.7k records and was killed at 452k).
    seg_cur = conn.cursor(name="verify_segments",
                          cursor_factory=psycopg2.extras.RealDictCursor)
    seg_cur.itersize = 2000
    seg_cur.execute("""SELECT s.author_pubkey, s.signature, s.merkle_proof, s.batch_root,
                          e.track_id::text tid, e.model_id::text model,
                          s.segment_index idx, s.vector::text vec,
                          p.chromaprint, p.duration_seconds, p.grid_version
                   FROM embedding_segments s
                   JOIN embeddings e ON e.id = s.embedding_id
                   LEFT JOIN analysis_sources p ON p.id = e.analysis_source_id
                   WHERE s.signature IS NOT NULL""")
    for r in seg_cur:
        if r["chromaprint"] is None:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"segment {r['tid'][:8]}#{r['idx']} UNLINKED")
            continue
        vh = rs.vector_hash(_vector_bytes(r["vec"]))
        payload = rs.segment_payload(r["author_pubkey"], r["tid"],
                                     r["chromaprint"], r["duration_seconds"],
                                     r["model"], r["idx"], vh,
                                     grid_version=r["grid_version"])
        if _seal_ok(payload, r):
            ok += 1
        else:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"segment {r['tid'][:8]}#{r['idx']}")
    seg_cur.close()
    logger.info("segments checked: %d valid, %d invalid", ok, bad)

    feat_cur = conn.cursor(name="verify_features",
                           cursor_factory=psycopg2.extras.RealDictCursor)
    feat_cur.itersize = 2000
    feat_cur.execute(f"""SELECT a.author_pubkey, a.signature, a.merkle_proof, a.batch_root,
                           a.track_id::text tid, a.analysis_version,
                           {', '.join('a.' + c for c in FEATURE_ORDER)},
                           p.chromaprint, p.duration_seconds
                    FROM audio_features a
                    LEFT JOIN analysis_sources p ON p.id = a.analysis_source_id
                    WHERE a.signature IS NOT NULL""")
    for r in feat_cur:
        if r["chromaprint"] is None:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"features {r['tid'][:8]} UNLINKED")
            continue
        fh = rs.blake2b_hex(canonical_features_blob(r))
        payload = rs.features_payload(r["author_pubkey"], r["tid"],
                                      r["chromaprint"], r["duration_seconds"],
                                      r["analysis_version"], fh)
        if _seal_ok(payload, r):
            ok += 1
        else:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"features {r['tid'][:8]}")
    feat_cur.close()

    inst_cur = conn.cursor(name="verify_instruments",
                           cursor_factory=psycopg2.extras.RealDictCursor)
    inst_cur.itersize = 2000
    inst_cur.execute("""SELECT i.author_pubkey, i.signature, i.merkle_proof, i.batch_root,
                           i.track_id::text tid, i.analysis_version, i.instruments,
                           p.chromaprint, p.duration_seconds
                    FROM track_instruments i
                    LEFT JOIN analysis_sources p ON p.id = i.analysis_source_id
                    WHERE i.signature IS NOT NULL""")
    for r in inst_cur:
        if r["chromaprint"] is None:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"instruments {r['tid'][:8]} UNLINKED")
            continue
        ih = rs.blake2b_hex(canonical_instruments_blob(r["instruments"]))
        payload = rs.instruments_payload(r["author_pubkey"], r["tid"],
                                         r["chromaprint"], r["duration_seconds"],
                                         r["analysis_version"], ih)
        if _seal_ok(payload, r):
            ok += 1
        else:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"instruments {r['tid'][:8]}")
    inst_cur.close()

    # Witness records carry their own copy of the stamp (signing_batches is
    # not theirs to rely on), and a signed row without one is waiting for an
    # analysis batch or the backstop by design — counted apart, not invalid.
    awaiting, newer = 0, 0
    w_cur = conn.cursor(name="verify_witness",
                        cursor_factory=psycopg2.extras.RealDictCursor)
    w_cur.itersize = 2000
    w_cur.execute("SELECT * FROM p2p_witness WHERE signature IS NOT NULL ORDER BY id")
    for r in w_cur:
        if r["witness_v"] not in witness.STATEMENTS:
            newer += 1                    # a newer node's statement: this code cannot read it
            continue
        holds = (witness.certificate_holds(r, TRUSTED_AUTHORITIES)
                 and rs.verify(witness.statement(r, r["author_pubkey"]),
                               r["signature"], r["author_pubkey"]))
        if holds and r["batch_root"] is None:
            awaiting += 1
            continue
        if holds and rs.verify_seal(
                witness.statement(r, r["author_pubkey"]), r["signature"], r["author_pubkey"],
                r["merkle_proof"], r["batch_root"],
                r["worker_date"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                str(r["worker_ip_hash"]), r["worker_sig"], r["worker_authority"],
                TRUSTED_AUTHORITIES, worker_version=int(r["timestamp_version"])):
            ok += 1
        else:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"witness {r['id']} ({r['subject'][:8]}, {r['channel']})")
    w_cur.close()
    logger.info("witness records: %d signed awaiting their stamp", awaiting)
    if newer:
        logger.warning("witness records: %d of a statement version this code does not know — "
                       "not checked", newer)

    logger.info("seal verification: %d valid, %d invalid", ok, bad)
    if bad_samples:
        logger.warning("invalid: %s", bad_samples)
    return bad == 0


def resign_timestamps():
    """Re-timestamp existing batches under the Worker's current format.

    Author signatures and Merkle roots depend on neither the IP nor the date,
    so re-submitting a root refreshes ONLY the Worker countersignature — the
    per-record seals (488k rows) are untouched, and the Worker preserves each
    root's original date, so authorship priority never regresses.

    Every batch is re-submitted and the WORKER decides what to refresh (it
    versions both the timestamp payload and the ip_hash derivation): a root
    already in the current format comes back byte-identical, so this stays
    idempotent without the client having to know which formats exist.

    STAMP_MAX_ROOTS roots per Worker request (a known root costs the
    identity's budget nothing), each page committed as it lands: a run that
    meets the address brake stops with its progress kept — re-run later for
    the rest (a root already refreshed comes back byte-identical)."""
    signer = _signer()
    if signer is None:
        return
    key, me = signer
    conn = connect()
    cur = conn.cursor()

    cur.execute("SELECT batch_root FROM signing_batches ORDER BY created_at")
    roots = [r["batch_root"] for r in cur.fetchall()]
    if not roots:
        logger.info("no batches to re-timestamp")
        return
    logger.info("re-timestamping %d batch(es)", len(roots))

    done = 0
    for i in range(0, len(roots), STAMP_MAX_ROOTS):
        page = roots[i:i + STAMP_MAX_ROOTS]
        try:
            out = _timestamp_roots(page, key, me)
        except NotaryThrottled as e:
            logger.warning("Worker throttled after %d of %d batch(es) — re-run "
                           "in %s to continue", done, len(roots),
                           f"{e.retry_after}s" if e.retry_after else "a minute")
            return
        version = int(out.get("v", rs.TIMESTAMP_VERSION))
        for ts in out["stamps"]:
            root = ts["root"]
            if (ts["authority"] not in birth_authority.TRUSTED_AUTHORITIES
                    or not rs.verify_timestamp(root, ts["date"], ts["ip_hash"], ts["sig"],
                                               ts["authority"], version)):
                conn.rollback()
                raise RuntimeError(f"re-timestamp failed verification: {root[:16]}")
            cur.execute("""UPDATE signing_batches
                           SET worker_date=%s, ip_hash=%s, worker_sig=%s,
                               authority=%s, timestamp_version=%s
                           WHERE batch_root=%s""",
                        (ts["date"], ts["ip_hash"], ts["sig"], ts["authority"],
                         version, root))
        conn.commit()
        done += len(page)
    logger.info("re-timestamped %d batch(es)", done)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", action="store_true",
                    help="re-verify the seal of every signed record; sign nothing")
    ap.add_argument("--resign", action="store_true",
                    help="re-timestamp existing batches under the current format "
                         "(adds ip_hash); signs no new records")
    ap.add_argument("--until-done", action="store_true",
                    help="keep running capped batches until nothing is left")
    ap.add_argument("--max-records", type=int, default=MAX_RECORDS_PER_BATCH,
                    help="records per batch (0 = uncapped)")
    ap.add_argument("--stage", choices=("sign", "stamp", "both"), default="both",
                    help="author-sign only, Worker-stamp only, or both (default)")
    a = ap.parse_args()
    if a.verify:
        sys.exit(0 if verify_all() else 1)
    if a.resign:
        resign_timestamps()
        sys.exit(0)
    run(stage=a.stage, limit=a.limit, dry_run=a.dry_run,
        until_done=a.until_done, max_records=a.max_records)
