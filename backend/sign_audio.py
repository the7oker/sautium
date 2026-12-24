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
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg2
import psycopg2.extras

import birth_authority
import record_sig as rs
from config import settings
from desktop import tls_trust
from desktop.p2p import sync_queries, terms, witness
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
    """pgvector text → the canonical float32-LE bytes vector_hash covers, read
    as the serve path reads it (record_sig.vector_text_values)."""
    return rs.vector_to_bytes(rs.vector_text_values(text))


def _halfvec_hash(text: str) -> str:
    """A lyric vector's hash (halfvec text → its half-precision bytes, which
    the text's values pack back to exactly), read as the serve path reads it
    (record_sig.vector_text_values)."""
    return rs.vector_hash(rs.halfvec_to_bytes(rs.vector_text_values(text)))


# A lyric vector signs when it is this node's own, of an LRCLIB text (the
# one source that travels, LYRICS-1 § 5.2) whose hash it keeps, of the
# pinned model and the current text rule — and only once the owner accepted
# the network's terms (desktop/p2p/terms.py), whose version its seal names.
_LYRICS_MODEL = rs.LYRICS_MODEL_UUID
_SIGNABLE_LYRICS = f"""(NOT l.imported AND l.text_source = 'lrclib' AND l.text_sha256 IS NOT NULL
                       AND l.model_id = '{_LYRICS_MODEL}'::uuid
                       AND l.text_rule = {rs.LYRICS_TEXT_RULE})"""


# The /timestamp request carries the node's identity (Ф20): the Worker prices
# stamps per identity from its birth ledger and answers with `not_before`,
# the earliest moment it wants this node's next stamp. The request signature
# reveals nothing new — root↔author is public in every peer's signing_batches.
STAMP_REQUEST_VERSION = 1
STAMP_MAX_ROOTS = 100

# What stamp() hands the notary: records stamped, the Worker's pace advice
# (epoch seconds, None when the Worker gave none), the seen_at of the oldest
# witness row still waiting for its stamp (None when none waits) — what the
# notary arms its witness backstop from —, and whether records may wait that
# this call did not look at (it took the cap, or an earlier batch alone).
StampResult = namedtuple("StampResult", "stamped not_before witness_waiting more")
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


class Batch:
    """One author's records under one Merkle root. Kept small, because it may
    wait for the Worker as long as the network is away: the keys and the 64
    bytes of each signature, 11 MB for 100 000 records, where their proofs
    take 370 — those are made again from it once there is a stamp to write."""
    __slots__ = ("author", "root", "keys", "signatures")

    def __init__(self, author: str, records: list):
        """`records`: (table, pk, author, signature), a table's together."""
        self.author = author
        self.keys: list = []                   # [(table, [pk, …])] in the tree's order
        for table, pk, _, _ in records:
            if not self.keys or self.keys[-1][0] != table:
                self.keys.append((table, []))
            self.keys[-1][1].append(pk)
        self.signatures = b"".join(bytes.fromhex(r[3]) for r in records)
        self.root: Optional[str] = None        # made_batch's

    def __len__(self) -> int:
        return len(self.signatures) // 64

    def signed(self):
        """Its signatures in the tree's order, as the records hold them."""
        return (self.signatures[i:i + 64].hex() for i in range(0, len(self.signatures), 64))

    def tree(self) -> tuple:
        """(root, the records' proofs in the tree's order)"""
        return rs.merkle_tree([rs.record_leaf(sig) for sig in self.signed()])

    def by_table(self):
        """(table, [(pk, signature), …]), 500 records at a time."""
        signed = self.signed()
        for table, pks in self.keys:
            for i in range(0, len(pks), 500):
                yield table, [(pk, next(signed)) for pk in pks[i:i + 500]]


def made_batch(author: str, records: list) -> tuple:
    """(the batch, its records' proofs)"""
    batch = Batch(author, records)
    batch.root, proofs = batch.tree()
    return batch, proofs


class Unanswered:
    """The batch the Worker was asked to stamp and gave no stamp for, kept by
    the notary from one stamp() to the next: the next one asks for that very
    root and reads no record for it (B-616). The Worker keeps a root's first
    date, so a root it took whose answer was lost is stamped once, whatever
    was signed since. Kept in memory alone: after a restart the batch is made
    once more, the same root where no record moved."""
    batch: Optional[Batch] = None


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


def _pending_tracks(cur, lyrics: bool) -> list:
    """Tracks with an unsigned analysis row under a first-hand signable
    source, or (`lyrics`: the owner accepted the terms) an unsigned lyric
    vector of its own. Driven from the unsigned rows — a bundle's by its
    count of them (embedding_seals), a record's by its partial index — not
    from the tens of thousands of signable tracks: this runs on every wake."""
    lyric = f"""
        UNION
        SELECT l.track_id::text FROM lyrics_embeddings l
         WHERE l.signature IS NULL AND {_SIGNABLE_LYRICS}""" if lyrics else ""
    cur.execute(f"""
        SELECT DISTINCT e.track_id::text AS tid
          FROM embedding_seals z
          JOIN embeddings e         ON e.id = z.embedding_id
          JOIN analysis_sources src ON src.id = e.analysis_source_id
         WHERE z.unsigned > 0 AND {_SIGNABLE_SRC} AND NOT {_OFF_GRID}
        UNION
        SELECT a.track_id::text
          FROM audio_features a
          JOIN analysis_sources src ON src.id = a.analysis_source_id
         WHERE a.signature IS NULL AND {_SIGNABLE_SRC}
        UNION
        SELECT i.track_id::text
          FROM track_instruments i
          JOIN analysis_sources src ON src.id = i.analysis_source_id
         WHERE i.signature IS NULL AND {_SIGNABLE_SRC}{lyric}""")
    return [r["tid"] for r in cur.fetchall()]


# The canon layer — the track bindings — joins the SAME batch as the audio
# records: one Merkle root, one Worker timestamp, one round trip. The rows are
# cheap to sign and there is no reason to pay for a second notarisation. The
# album layer (albums, tracklist rows) signed here until 2026-12-08
# (CARRY-BY-ID-1): no node verified its seals, and its one reader, the carry's
# album condition, is gone.
#
# Only NOT imported rows. A signature here says "my canon held this" —
# signing a row a peer sent us would restate their observation as our own, and
# the network would lose the one thing these signatures are for.
#
# The Last.fm-fetched tables (bios, tags, similars, track stats, genre
# descriptions) were signed here until 2026-09-19; they are node-local now
# (migration 019, no seal columns) — nothing Last.fm answered goes on the wire.
_ENRICHMENT_SOURCES = {
    "track_mbid": ("""
        SELECT tm.recording_mbid AS id, tm.xmin::text AS read_as, tm.track_id::text AS entity,
               '' AS source, tm.created_at AS fetched_at,
               tm.recording_mbid::text AS recording_mbid,
               tm.confidence::text AS confidence, tm.matcher_version
        FROM track_mbids tm
        WHERE tm.signature IS NULL AND NOT tm.imported""", "track_mbids"),
}

# UPDATE-phase PK column and cast per table; everything not listed uses the
# SERIAL `id`. track_mbids is keyed by the MBID itself.
_TABLE_PK = {"track_mbids": ("recording_mbid", "uuid")}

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
                 "lyrics_embeddings": "track_id", "track_mbids": "track_id"}


def _collect_enrichment(cur, author, key, pending, chunk=20000, budget=None) -> int:
    """Append signed enrichment records to `pending`, at most `budget` of
    them (None = all). Returns how many."""
    added = 0
    for kind, (sql, table) in _ENRICHMENT_SOURCES.items():
        if budget is not None and added >= budget:
            break
        cur.execute(sql)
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


def sign(conn, limit=None, dry_run=False,
         max_records=MAX_RECORDS_PER_BATCH) -> SignResult:
    """Stage 1 — author-sign every record that became signable. Local and
    instant: no Worker, no batch. Returns the records signed and the records
    tried (SignResult); a call that tried the cap means more are waiting, so
    loop until it tries fewer to drain a backlog.

    The analysis layer is found from its unsigned rows (cheap on every
    wake), the bindings likewise. Witness records sign first, in their own
    transaction (sign_witness)."""
    signer = _signer()
    if signer is None:
        return SignResult(0, 0)
    key, author = signer
    witnessed = _sign_witness(conn, key, author, dry_run=dry_run, max_records=max_records)
    cur = conn.cursor()

    accepted = terms.accepted_version(conn)
    track_ids = sorted(_pending_tracks(cur, accepted is not None))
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

        if accepted is not None:
            cur.execute(f"""
                SELECT l.id, l.xmin::text AS read_as, l.vector::text AS vec, l.chunk_index,
                       l.chunks, l.text_sha256, l.precision::text AS precision
                FROM lyrics_embeddings l
                WHERE l.track_id = %(tid)s AND l.signature IS NULL AND {_SIGNABLE_LYRICS}
                ORDER BY l.chunk_index""", params)
            for lyr in cur.fetchall():
                payload = rs.lyrics_vector_payload(
                    author, tid, lyr["text_sha256"], rs.LYRICS_TEXT_RULE, _LYRICS_MODEL,
                    rs.LYRICS_MODEL_REVISION, lyr["precision"], lyr["chunk_index"],
                    lyr["chunks"], _halfvec_hash(lyr["vec"]), accepted)
                pending.append(("lyrics_embeddings", lyr["id"], rs.sign(payload, key), tid,
                                lyr["read_as"]))

    budget = max(0, max_records - len(pending)) if max_records else None
    enriched = _collect_enrichment(cur, author, key, pending, budget=budget)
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
        # is. Optimistic: nothing is locked across the signing.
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
            # a lyric vector's seal names the terms version it was signed under
            named = f", terms_version = {int(accepted)}" if table == "lyrics_embeddings" else ""
            psycopg2.extras.execute_values(
                cur,
                f"""UPDATE {table} AS t
                       SET author_pubkey = v.author, signature = v.sig{named}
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
_STAMP_TABLES = ("embedding_segments", "audio_features", "track_instruments",
                 "lyrics_embeddings", "track_mbids", _WITNESS_TABLE)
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


def _signed_unstamped(cur, max_records, witness_only: bool) -> list:
    """(table, pk, author, signature) of the records that wait for a stamp,
    `max_records` of them at most, in the order their batch's tree takes."""
    pending: list = []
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
    return pending


def _still_waits(cur, batch: Batch) -> bool:
    """Whether any record of the batch waits still, under the signature its
    root covers. All of them may have gone while the Worker was away: signed
    again over other content, or stamped by the command line."""
    for table, page in batch.by_table():
        pk_col, pk_cast = _TABLE_PK.get(table, ("id", "int"))
        if psycopg2.extras.execute_values(
                cur,
                f"""SELECT 1 FROM {table} AS t JOIN (VALUES %s) AS v(pk, sig)
                                              ON t.{pk_col} = v.pk AND t.signature = v.sig
                     WHERE t.batch_root IS NULL LIMIT 1""",
                page, template=f"(%s::{pk_cast}, %s)", page_size=500, fetch=True):
            return True
    return False


def _write_stamp(cur, batch: Batch, proofs: list, ts) -> int:
    """The stamp `ts` with each record's proof on the batch's records, those
    that hold the signature its root covers still. Returns how many took it."""
    proof = iter(proofs)
    done, of = {}, dict.fromkeys((table for table, _ in batch.keys), 0)
    for table, page in batch.by_table():
        pk_col, pk_cast = _TABLE_PK.get(table, ("id", "int"))
        rows = [(pk, sig, batch.root, json.dumps(next(proof))) for pk, sig in page]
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
                        int(ts["v"])) for row in rows],
                template=("(%s::bigint, %s, %s, %s, %s::timestamptz, %s::uuid, "
                          "%s, %s, %s::smallint)"),
                page_size=500,
            )
        else:
            # The signature predicate is the seal: a row re-signed since the
            # batch was made holds a leaf this tree never had, so it stays
            # unstamped for the next batch instead of carrying a proof that
            # would never verify.
            psycopg2.extras.execute_values(
                cur,
                f"""UPDATE {table} AS t
                       SET batch_root = v.root, merkle_proof = v.proof::jsonb
                      FROM (VALUES %s) AS v(pk, sig, root, proof)
                     WHERE t.{pk_col} = v.pk AND t.signature = v.sig
                       AND t.batch_root IS NULL""",
                rows, template=f"(%s::{pk_cast}, %s, %s, %s)", page_size=500,
            )
        done[table] = done.get(table, 0) + cur.rowcount
        of[table] += len(rows)
    for table, stamped in done.items():
        if stamped < of[table]:
            logger.warning("%d of %d %s rows changed since the batch was made — "
                           "left for the next stamp", of[table] - stamped, of[table], table)
        logger.info("stamped %d rows in %s", stamped, table)
    return sum(done.values())


def stamp(conn, dry_run=False, max_records=MAX_RECORDS_PER_BATCH,
          witness_only=False, unanswered: Optional[Unanswered] = None) -> StampResult:
    """Stage 2 — one Merkle batch over everything signed but not yet
    stamped, one Worker call, root + proofs written back. The only stage
    on the network, so the only one that can fail or be throttled
    (NotaryThrottled) — and failing loses nothing: the signatures stay and
    the next call finds them again. One batch per author key, so a rotated
    identity's leftovers stamp under their own author (the request itself
    is signed by the CURRENT key — the identity the Worker prices).

    The batch the Worker gave no stamp for stays in `unanswered` (the
    notary's), and the next call with it asks for that batch and nothing
    else: what was signed meanwhile, and the other authors' records, are the
    call after that one's (`more`). A record signed again meanwhile is left
    for its own batch; a batch none of whose records waits any more is let go
    and the Worker is not asked for it. No transaction is open while the
    Worker is asked.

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

    Returns the records stamped, the Worker's `not_before`, the seen_at of
    the oldest witness row still waiting, and whether more may wait."""
    signer = _signer()
    if signer is None:
        return StampResult(0, None, None, False)
    key, me = signer
    cur = conn.cursor()
    unanswered = unanswered or Unanswered()
    held = unanswered.batch
    if held is not None and not _still_waits(cur, held):
        logger.info("batch %s: none of its %d record(s) waits for a stamp any more — let go",
                    held.root[:16], len(held))
        held = unanswered.batch = None
    if held is not None:
        batches, more = [(held, None)], True
    else:
        pending = _signed_unstamped(cur, max_records, witness_only)
        more = bool(max_records) and len(pending) >= max_records
        if not pending:
            waiting = _oldest_waiting_witness(cur)
            conn.rollback()
            return StampResult(0, None, waiting, False)
        by_author: dict = {}
        for rec in pending:
            by_author.setdefault(rec[2], []).append(rec)
        batches = (made_batch(author, recs) for author, recs in by_author.items())

    stamped, not_before, clashes = 0, None, []
    for batch, proofs in batches:
        root, author = batch.root, batch.author
        logger.info("batch: %d records by %s…, root %s%s", len(batch), author[:8], root[:16],
                    " (asked for again)" if batch is held else "")
        if dry_run:
            stamped += len(batch)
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
                        "that stamp", root[:16], ts["date"], len(batch))
        elif ts is None or ts["author_pubkey"] == author:
            # What is read is read: half a minute of a Worker that does not
            # answer holds no lock of this database's
            conn.rollback()
            unanswered.batch = batch
            fresh = _timestamp_root(root, key, me)
            welcome = fresh.get("not_before")
            not_before = welcome or not_before
            if not _stamp_holds(root, fresh):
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
            unanswered.batch = None
            logger.error("batch root %s of %s's %d record(s) is held under author %s — "
                         "left unstamped", root, author, len(batch), ts["author_pubkey"])
            clashes.append((root, author, ts["author_pubkey"]))
            continue
        took = _write_stamp(cur, batch, proofs or batch.tree()[1], ts)
        conn.commit()
        unanswered.batch = None
        logger.info("stamped %d record(s) in batch %s @ %s (next stamp welcome %s)",
                    took, root[:16], ts["date"],
                    "any time" if not welcome
                    else time.strftime("%H:%M:%SZ", time.gmtime(welcome)))
        stamped += took

    if dry_run:
        conn.rollback()
        logger.info("dry-run — %d record(s) would stamp, not timestamped or stored",
                    stamped)
        return StampResult(stamped, None, None, more)
    if more and held is None:
        logger.info("batch capped at %d records — run again to continue",
                    max_records)
    waiting = _oldest_waiting_witness(cur)
    conn.rollback()
    result = StampResult(stamped, not_before, waiting, more)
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
            n = sign(conn, limit=limit, dry_run=dry_run,
                     max_records=max_records)
            total += n.signed
            if not until_done or dry_run or n.tried < max_records or not max_records:
                break
    if stage in ("stamp", "both"):
        while True:
            result = stamp(conn, dry_run=dry_run, max_records=max_records)
            total += result.stamped
            if not until_done or dry_run or not result.more:
                break
    conn.close()
    return total


def verify_all() -> bool:
    """Re-verify the seal of every signed record against the stored content.

    For each signed segment / audio_features / track_instruments / lyric row it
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

    lyr_cur = conn.cursor(name="verify_lyrics",
                          cursor_factory=psycopg2.extras.RealDictCursor)
    lyr_cur.itersize = 2000
    lyr_cur.execute("""SELECT l.author_pubkey, l.signature, l.merkle_proof, l.batch_root,
                              l.track_id::text tid, l.model_id::text model, l.vector::text vec,
                              l.chunk_index, l.chunks, l.text_sha256, l.text_rule,
                              l.precision::text AS precision, l.terms_version
                         FROM lyrics_embeddings l WHERE l.signature IS NOT NULL""")
    for r in lyr_cur:
        try:
            payload = rs.lyrics_vector_payload(
                r["author_pubkey"], r["tid"], r["text_sha256"], r["text_rule"], r["model"],
                rs.LYRICS_MODEL_REVISION, r["precision"], r["chunk_index"], r["chunks"],
                _halfvec_hash(r["vec"]), r["terms_version"])
        except (ValueError, TypeError):
            payload = None
        if payload and _seal_ok(payload, r):
            ok += 1
        else:
            bad += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"lyrics {r['tid'][:8]}/{r['chunk_index']}")
    lyr_cur.close()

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
