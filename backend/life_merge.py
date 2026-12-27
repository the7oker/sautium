"""Merge my own life data out of a node backup (docs/design/BACKUP.md,
Product C) — the "two nodes, one person" case: a laptop and a desktop, or
an old backup after a rebuild. What the owner DID — listens, listening
sessions, friends and their messages, AI chats, gear, a handful of
preferences — is unioned into this database by natural key, so a second run
changes nothing. Nothing the owner did is replaced or removed; the one row
that gives way is an imported Last.fm record, to the native record of the
same listen (play_stats.same_listen). Witness records (p2p_witness) are
evidence, only ever added: of two records of one sighting the one here
stays, and the database would refuse the merge any change or deletion.
Enrichment inside the file is not touched: that travels as a share export
through the gate (Product B), like anyone else's.

The file is a Product-A `.sbk` of the same account: its key is this node's or
one it retired, and the seed this node holds of it opens it — nothing is
typed (SEC-S5). Its `pg_dump`
member streams through `pg_restore --data-only -t <life tables> -f -` — one
pass, nothing decrypted on disk — and the SQL text that comes out is COPY'd
into a scratch schema (`_merge`) inside this very database, in the same
transaction the keyed inserts then run in: a failure anywhere rolls the
scratch and the merge back together, and PostgreSQL itself needs no cleanup
after a crash. Rows that name a track this node does not know (a phantom
listened to elsewhere) wait — a later merge picks them up once the track has
arrived through the sync or a share import — and everything else lands.

`local_play_stats` is never merged: it is recomputed from the merged history
(play_stats.PLAY_STATS_SQL, the tracker's own definition), so two clones'
histories merged in either order give the same numbers as one history would.
"""

import logging
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from desktop import node_backup as nb
from desktop.p2p.identity_registry import REFUSED_SQL
from playback.sessions import grow_session, rebuild_imported_sessions
from play_stats import LISTENS_LOCK_KEY, refresh_play_stats, repair_naive_listen_times, same_listen
from sql_queries import best_rip_order, live_spans

logger = logging.getLogger(__name__)

SCRATCH = "_merge"

# Every table the merge reads out of the dump; a backup written before one of
# them existed simply yields it empty.
LIFE_TABLES = (
    "listening_history", "demo_plays", "listening_sessions", "session_tracks",
    "invite_tokens", "sent_invites",
    "friends", "friend_rights", "friend_grants", "friend_grant_rights", "p2p_messages",
    "friend_requests", "chat_sessions", "chat_messages",
    "gear_brands", "gear_models", "user_gear", "gear_pair_notes", "user_profile",
    "p2p_identities", "p2p_node_bans", "p2p_witness", "user_settings",
    # Comparisons by ear (AB-1), and the HQPlayers they were made on — read
    # to map a sitting to this node's row of the same HQPlayer, never merged
    "hqp_endpoints", "hqp_ab_sittings", "hqp_ab_duels", "hqp_ab_slips",
    # The records the owner withholds from serving (TERMS-1). His acceptance
    # of the network's terms (terms_accepted) is not among these: a node set
    # up anew asks for it again.
    "withheld_records",
)

# Preferences of the person, never of the machine: no hosts, ports, paths,
# secrets, tokens, nor anything a node computes about itself (`sync.last_at`,
# `p2p.load`, the reachability verdict) — a subset of the restore's
# node_backup.PERSON_SETTINGS (tests/test_restore_fit.py). A key already set
# here wins.
SETTINGS_ALLOWLIST = frozenset({
    "discovery.phantom_layer", "radio.streamed",
    # where music beyond his library shows (routers.settings.PHANTOM_PLACES)
    "phantoms.favourite_artists", "phantoms.recommendations", "phantoms.similar_tracks",
    "phantoms.similar_artists", "phantoms.missing_albums", "phantoms.popular_tracks",
    "phantoms.similar_albums", "phantoms.genre_artists", "phantoms.discovery", "phantoms.assistant",
    "sync.p2p_enabled", "sync.auto_interval_min", "sync.announce_limit", "sync.carry_limit",
    "p2p.gate_mode",
    "enrichment.background_enabled", "enrichment.lyrics_whole_library", "enrichment.after_music_min",
    "lastfm.scrobbling_enabled", "lastfm.now_playing", "listenbrainz.submit", "albums.sort", "ui.language",
    "support.diagnostics_enabled", "ai.canonization_enabled",
    "dumps.window_start", "dumps.window_hours", "dumps.window_zone",
    "quiet.window_start", "quiet.window_hours", "quiet.window_zone",
})

ProgressFn = Callable[..., None]

_COPY_LINE = re.compile(r'^COPY (?:"?[\w]+"?\.)?"?(\w+)"? \((.*)\) FROM stdin;$')


# ---------------------------------------------------------------------------
# Same account
# ---------------------------------------------------------------------------

def check_same_account(manifest: dict, *, pubkey: str, previous: List[str]) -> None:
    """The merge takes this account's own backups only: the key the backup
    names is the node's current one or one it retired (a renamed account is
    the same person; a friend's backup is not). The merge's own words for
    what is structural since SEC-S5 — a backup of no key this node holds
    cannot open (node_backup.BackupReader.unlock_with_seeds)."""
    node = manifest.get("node") or {}
    key = str(node.get("pubkey") or "").lower()
    if key and (key == pubkey.lower() or key in {p.lower() for p in previous}):
        return
    raise nb.Refused(f"the backup belongs to another identity ({node.get('username') or '?'}, "
                     f"{key[:12]}…) — the merge takes this account's own backups only")


# ---------------------------------------------------------------------------
# pg_restore's SQL text → the scratch schema
# ---------------------------------------------------------------------------

class _CopyData:
    """File-like over one COPY block of pg_restore's output: `read()` hands
    the rows to copy_expert as they arrive and stops at the terminator."""

    def __init__(self, stream):
        self._stream = stream
        self.rows = 0
        self.done = False

    def read(self, size: int = -1) -> bytes:
        if self.done:
            return b""
        out, n = [], 0
        while size < 0 or n < size:
            line = self._stream.readline()
            if not line:
                raise nb.BackupError("pg_restore's output ended inside a COPY block")
            if line.endswith(b"\r\n"):
                line = line[:-2] + b"\n"
            if line == b"\\.\n":
                self.done = True
                break
            out.append(line)
            n += len(line)
            self.rows += 1
        return b"".join(out)

    def drain(self) -> None:
        while not self.done:
            self.read(1 << 16)


def copy_blocks(stream) -> Iterator[Tuple[str, List[str], _CopyData]]:
    """(table, columns, rows) for every `COPY … FROM stdin;` block in a
    pg_restore script; everything else in it (the `\\restrict` guard, SETs,
    sequence resets) is passed over. Each block must be consumed or drained
    before the next is asked for — the stream is read once."""
    while True:
        line = stream.readline()
        if not line:
            return
        m = _COPY_LINE.match(line.rstrip(b"\r\n").decode("utf-8", "replace"))
        if not m:
            continue
        columns = [c.strip().strip('"') for c in m.group(2).split(",")]
        data = _CopyData(stream)
        yield m.group(1), columns, data
        data.drain()


def _live_columns(cur, table: str) -> List[str]:
    cur.execute("""SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = %s
                    ORDER BY ordinal_position""", (table,))
    return [r[0] for r in cur.fetchall()]


def _create_scratch_table(cur, table: str, columns: List[str]) -> None:
    """The live table's shape (types, NOT NULLs, defaults — no constraints, no
    triggers, no indexes) plus, as text, any column the dump has and the live
    schema no longer does."""
    cur.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {}.{} (LIKE {} INCLUDING DEFAULTS)").format(
        sql.Identifier(SCRATCH), sql.Identifier(table), sql.Identifier("public", table)))
    live = set(_live_columns(cur, table))
    for c in columns:
        if c not in live:
            cur.execute(sql.SQL("ALTER TABLE {}.{} ADD COLUMN IF NOT EXISTS {} text").format(
                sql.Identifier(SCRATCH), sql.Identifier(table), sql.Identifier(c)))


def load_scratch(reader: nb.BackupReader, target: nb.PgTarget, conn, *, tables: List[str],
                 progress: ProgressFn, cancel: threading.Event,
                 file_size: Optional[int] = None) -> Tuple[Dict[str, int], Dict[str, bytes]]:
    """Stream the dump member through pg_restore and COPY the selected tables
    into the scratch schema on `conn` (its open transaction). A feeder thread
    writes the decrypted dump into pg_restore while this thread reads the
    script out of it — the two pipes must move together or neither does.
    Returns per-table row counts and the identity members that follow the
    dump in the file (already verified by the reader)."""
    stderr = tempfile.TemporaryFile()
    cmd = [target.tool("pg_restore"), "--data-only", "--no-owner", "-f", "-"]
    for t in tables:
        cmd += ["-t", t]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                            env=target.tool_env(), **nb._spawn_kwargs(False))
    identity: Dict[str, bytes] = {}
    feeder_error: List[BaseException] = []

    def feed() -> None:
        try:
            dump_seen = False
            for member in reader.remaining_members():
                if member.name == nb.DB_MEMBER:
                    dump_seen = True
                    last_report = time.monotonic()
                    try:
                        for block in member.chunks():
                            if cancel.is_set():
                                raise nb.Cancelled("merge cancelled")
                            proc.stdin.write(block)
                            now = time.monotonic()
                            if now - last_report >= 0.5:
                                last_report = now
                                progress("reading", bytes=reader.bytes_read, total=file_size)
                    except BrokenPipeError:
                        pass                      # pg_restore is gone; its exit code speaks
                    finally:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                elif member.name.startswith(nb.IDENTITY_PREFIX):
                    rel = member.name[len(nb.IDENTITY_PREFIX):]
                    if not nb.identity_member(rel):
                        raise nb.Tampered(f"backup member {member.name[:200]!r} is no file of "
                                          "the identity folder")
                    identity[rel] = member.read()
                else:
                    raise nb.Tampered(f"unexpected member {member.name}")
            if not dump_seen:
                raise nb.Tampered("the backup has no database dump")
        except BaseException as e:               # handed to the main thread below
            feeder_error.append(e)
            try:
                proc.stdin.close()
            except OSError:
                pass

    feeder = threading.Thread(target=feed, name="merge-feed", daemon=True)
    feeder.start()
    counts: Dict[str, int] = {}
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SCRATCH)))
            for table, columns, data in copy_blocks(proc.stdout):
                if cancel.is_set():
                    raise nb.Cancelled("merge cancelled")
                if table not in tables:
                    continue                      # drained by copy_blocks
                _create_scratch_table(cur, table, columns)
                stmt = sql.SQL("COPY {}.{} ({}) FROM STDIN").format(
                    sql.Identifier(SCRATCH), sql.Identifier(table),
                    sql.SQL(", ").join(sql.Identifier(c) for c in columns))
                cur.copy_expert(stmt.as_string(conn), data)
                counts[table] = counts.get(table, 0) + data.rows
                progress("loading", table=table, rows=counts[table])
            for table in tables:
                if table not in counts:
                    _create_scratch_table(cur, table, [])
                    counts[table] = 0
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        feeder.join()
        stderr.close()
        raise
    rc = proc.wait()
    feeder.join()
    try:
        if feeder_error:
            raise feeder_error[0]
        if rc != 0:
            raise nb.BackupError(f"pg_restore failed (exit {rc}): {nb._stderr_tail(stderr)}")
    finally:
        stderr.close()
    return counts, identity


# ---------------------------------------------------------------------------
# The keyed union
# ---------------------------------------------------------------------------

def _cols(cur, table: str, exclude: Tuple[str, ...] = ()) -> Tuple[sql.SQL, sql.SQL]:
    """(`a, b, c`, `s.a, s.b, s.c`) over the live table's columns — a whole-row
    insert that follows the schema instead of restating it."""
    names = [c for c in _live_columns(cur, table) if c not in exclude]
    return (sql.SQL(", ").join(sql.Identifier(c) for c in names),
            sql.SQL(", ").join(sql.Identifier("s", c) for c in names))


def _whole_rows(cur, table: str, *, where: sql.SQL = sql.SQL("TRUE"),
                exclude: Tuple[str, ...] = ()) -> int:
    into, from_ = _cols(cur, table, exclude)
    cur.execute(sql.SQL("INSERT INTO {t} ({into}) SELECT {from_} FROM {s}.{t} s WHERE {where} "
                        "ON CONFLICT DO NOTHING").format(
        t=sql.Identifier(table), into=into, from_=from_, s=sql.Identifier(SCRATCH), where=where))
    return cur.rowcount


_MEDIA_FILE_FOR = ("(SELECT mf.id FROM media_files mf WHERE mf.track_id = {track} "
                   f"ORDER BY {best_rip_order('mf')} LIMIT 1)")

# The album a slot of the other machine's evening was queued from. One that
# goes by another id here — a rename is a new id, and a card the canon put
# under its artist's name has his (canon.occurrence.ids_follow_artists) — is
# the album of the track's file, as playback.sessions reads its own queue's.
_ALBUM_FOR = f"""COALESCE((SELECT a.id FROM albums a WHERE a.id = {{slot}}.album_id),
                           (SELECT av.album_id FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                             WHERE {{slot}}.album_id IS NOT NULL
                               AND mf.id = {_MEDIA_FILE_FOR.format(track='{slot}.track_id')}))"""


def merge_life(conn, *, progress: Optional[ProgressFn] = None, own_keys: List[str] = (),
               same_key: bool = True) -> dict:
    """Union the scratch schema into the live tables on `conn`'s open
    transaction. Returns {"merged": {what: rows added}, "waiting": {…}} —
    `waiting` counts what named a track this node does not know yet.
    `own_keys`: this node's key and the keys it retired; `same_key`: the
    backup was written under this node's current key."""
    progress = progress or (lambda *_a, **_k: None)
    merged: Dict[str, int] = {}
    waiting: Dict[str, int] = {}
    with conn.cursor() as cur:
        def run(stmt: str, params=None) -> int:
            cur.execute(stmt.replace("_S_", SCRATCH), params)
            return cur.rowcount

        # --- invite tokens: parents of friends.source_token_id; revoked on
        # either side is revoked.
        progress("merging", what="friends")
        merged["tokens"] = _whole_rows(cur, "invite_tokens")
        run("""UPDATE invite_tokens t SET revoked_at = s.revoked_at FROM _S_.invite_tokens s
                WHERE s.id = t.id AND s.revoked_at IS NOT NULL AND t.revoked_at IS NULL""")
        # --- sent invites by the invite's id (a row from before the id never
        # matches an acceptance, so it is left behind); taken on either side
        # is taken.
        merged["invites"] = run("""
            INSERT INTO sent_invites (to_email, sent_at, invite_id, taken_at)
            SELECT s.to_email, s.sent_at, s.invite_id, s.taken_at FROM _S_.sent_invites s
             WHERE s.invite_id IS NOT NULL
            ON CONFLICT (invite_id) DO NOTHING""")
        run("""UPDATE sent_invites i SET taken_at = s.taken_at FROM _S_.sent_invites s
                WHERE s.invite_id = i.invite_id AND s.taken_at IS NOT NULL AND i.taken_at IS NULL""")

        # --- friends by public key. A friend who rotated: the newer key wins
        # on whichever side has it (chat_service applies a rotation the same
        # way), and a row still waiting for its key ('pending:<invite>') is
        # bound when the other side already has the key.
        run("""UPDATE friends f
                  SET previous_public_key_hex = f.public_key_hex,
                      public_key_hex = s.public_key_hex, invite_code = s.invite_code
                 FROM _S_.friends s
                WHERE s.previous_public_key_hex = f.public_key_hex
                  AND s.public_key_hex NOT LIKE 'pending:%'
                  AND NOT EXISTS (SELECT 1 FROM friends x WHERE x.public_key_hex = s.public_key_hex)""")
        run("""UPDATE friends f
                  SET public_key_hex = s.public_key_hex,
                      username = COALESCE(NULLIF(s.username, ''), f.username),
                      display_name = COALESCE(f.display_name, s.display_name),
                      bound_identity = COALESCE(f.bound_identity, s.bound_identity)
                 FROM _S_.friends s
                WHERE f.public_key_hex = 'pending:' || f.invite_code
                  AND s.invite_code = f.invite_code AND s.public_key_hex NOT LIKE 'pending:%'
                  AND (f.key_fingerprint IS NULL OR f.key_fingerprint
                       = substring(sha256(decode(s.public_key_hex, 'hex')) FROM 1 FOR 16))
                  AND NOT EXISTS (SELECT 1 FROM friends x WHERE x.public_key_hex = s.public_key_hex)""")
        # A row waiting on both sides keeps the key the backup's names, when
        # this one names none.
        run("""UPDATE friends f SET key_fingerprint = s.key_fingerprint
                 FROM _S_.friends s
                WHERE s.public_key_hex = f.public_key_hex AND f.public_key_hex LIKE 'pending:%'
                  AND f.key_fingerprint IS NULL AND s.key_fingerprint IS NOT NULL""")
        run("""UPDATE friends f SET accepted_invite_id = s.accepted_invite_id
                 FROM _S_.friends s
                WHERE s.public_key_hex = f.public_key_hex AND f.public_key_hex LIKE 'pending:%'
                  AND f.accepted_invite_id IS NULL AND s.accepted_invite_id IS NOT NULL
                  AND f.key_fingerprint = s.key_fingerprint""")
        merged["friends"] = run("""
            INSERT INTO friends (username, public_key_hex, invite_code, display_name, added_at,
                                 last_seen, is_blocked, previous_public_key_hex, city, bio,
                                 avatar_cover_id, source, source_token_id, join_token_id,
                                 favorite, last_activity_at, bound_identity, key_fingerprint,
                                 accepted_invite_id)
            SELECT s.username, s.public_key_hex, s.invite_code, s.display_name, s.added_at,
                   s.last_seen, s.is_blocked, s.previous_public_key_hex, s.city, s.bio,
                   (SELECT c.id FROM covers c WHERE c.id = s.avatar_cover_id), s.source,
                   (SELECT t.id FROM invite_tokens t WHERE t.id = s.source_token_id),
                   s.join_token_id, s.favorite, s.last_activity_at, s.bound_identity,
                   s.key_fingerprint, s.accepted_invite_id
              FROM _S_.friends s
             WHERE NOT EXISTS (SELECT 1 FROM friends f
                                WHERE f.previous_public_key_hex = s.public_key_hex
                                   OR (s.invite_code <> '' AND f.invite_code = s.invite_code))
            ON CONFLICT DO NOTHING""")
        run("""UPDATE friends f SET is_blocked = TRUE FROM _S_.friends s
                WHERE s.public_key_hex = f.public_key_hex AND s.is_blocked AND NOT f.is_blocked""")
        # --- requests waiting for Add back, by the adder's code: the later
        # add's time, dismissed on either side is dismissed, the later answer
        # holds; one under a code another key's request holds keeps this
        # node's; one a contact on the merged side holds is answered.
        merged["requests"] = run("""
            INSERT INTO friend_requests (invite_code, public_key_hex, username, requested_at, ignored_at,
                                         answered_at)
            SELECT s.invite_code, s.public_key_hex, s.username, s.requested_at, s.ignored_at, s.answered_at
              FROM _S_.friend_requests s
            ON CONFLICT (invite_code) DO NOTHING""")
        run("""UPDATE friend_requests r
                  SET requested_at = GREATEST(r.requested_at, s.requested_at),
                      ignored_at = COALESCE(r.ignored_at, s.ignored_at),
                      answered_at = GREATEST(r.answered_at, s.answered_at)
                 FROM _S_.friend_requests s
                WHERE s.invite_code = r.invite_code AND s.public_key_hex = r.public_key_hex""")
        run("""UPDATE friend_requests r SET answered_at = r.requested_at
                WHERE r.answered_at IS DISTINCT FROM r.requested_at
                  AND EXISTS (SELECT 1 FROM friends f WHERE f.public_key_hex = r.public_key_hex
                                 OR lower(f.invite_code) = lower(r.invite_code))""")
        merged["rights"] = run("""
            INSERT INTO friend_rights (friend_id, p2p_right)
            SELECT f.id, r.p2p_right
              FROM _S_.friend_rights r
              JOIN _S_.friends sf ON sf.id = r.friend_id
              JOIN friends f ON f.public_key_hex = sf.public_key_hex
            ON CONFLICT DO NOTHING""")
        run("""INSERT INTO friend_grants (friend_id, token_id, issuer_pubkey_hex, issued_at,
                                          expires_at, signature)
               SELECT f.id, g.token_id, g.issuer_pubkey_hex, g.issued_at, g.expires_at, g.signature
                 FROM _S_.friend_grants g
                 JOIN _S_.friends sf ON sf.id = g.friend_id
                 JOIN friends f ON f.public_key_hex = sf.public_key_hex
               ON CONFLICT DO NOTHING RETURNING friend_id""")
        granted = [r[0] for r in cur.fetchall()]
        merged["grants"] = len(granted)
        if granted:
            run("""INSERT INTO friend_grant_rights (friend_id, p2p_right)
                   SELECT f.id, gr.p2p_right
                     FROM _S_.friend_grant_rights gr
                     JOIN _S_.friends sf ON sf.id = gr.friend_id
                     JOIN friends f ON f.public_key_hex = sf.public_key_hex
                    WHERE f.id = ANY(%(ids)s)
                   ON CONFLICT DO NOTHING""", {"ids": granted})
        merged["messages"] = run("""
            INSERT INTO p2p_messages (friend_id, direction, content, "timestamp", delivered,
                                      read, message_uuid, sender_sig, sent_at)
            SELECT f.id, m.direction, m.content, m."timestamp", m.delivered, m.read, m.message_uuid,
                   m.sender_sig, m.sent_at
              FROM _S_.p2p_messages m
              JOIN _S_.friends sf ON sf.id = m.friend_id
              JOIN friends f ON f.public_key_hex = sf.public_key_hex
             WHERE m.message_uuid IS NOT NULL
            ON CONFLICT DO NOTHING""")

        # --- listens. The file this machine has for the track, if any, stands
        # in for the other machine's file id. A backup written before
        # 2026-09-24 carries the tracker's naive-time starts — repaired first,
        # or the same listen would miss its twin here. Two native records are
        # one listen only by their exact (track, start) key: two machines can
        # play at once. Where one side is an imported scrobble, "the same
        # listen" is play_stats.same_listen — time alone — and the native
        # record wins, whichever side holds it.
        progress("merging", what="listens")
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
        repair_naive_listen_times(cur, f"{SCRATCH}.listening_history")
        run(f"""DELETE FROM listening_history h
                 WHERE h.source <> 'sautium'
                   AND EXISTS (SELECT 1 FROM _S_.listening_history s
                                WHERE s.source = 'sautium'
                                  AND EXISTS (SELECT 1 FROM tracks t WHERE t.id = s.track_id)
                                  AND {same_listen('s', 'h.started_at')})
                RETURNING h.track_id""")
        replaced = cur.fetchall()
        run(f"""INSERT INTO listening_history (media_file_id, track_id, started_at, ended_at,
                                               duration_listened, percent_listened, completed,
                                               skipped, created_at, source)
                SELECT DISTINCT ON (s.track_id, s.started_at)
                       {_MEDIA_FILE_FOR.format(track='s.track_id')},
                       s.track_id, s.started_at, s.ended_at, s.duration_listened,
                       s.percent_listened, s.completed, s.skipped, s.created_at, s.source
                  FROM _S_.listening_history s
                 WHERE EXISTS (SELECT 1 FROM tracks t WHERE t.id = s.track_id)
                   AND NOT EXISTS (SELECT 1 FROM listening_history h
                                    WHERE h.track_id = s.track_id AND h.started_at = s.started_at)
                   AND NOT (s.source <> 'sautium' AND (
                           EXISTS (SELECT 1 FROM listening_history h
                                    WHERE {same_listen('h', 's.started_at')})
                        OR EXISTS (SELECT 1 FROM _S_.listening_history n
                                    WHERE n.source = 'sautium'
                                      AND {same_listen('n', 's.started_at')})))
                 ORDER BY s.track_id, s.started_at, s.id
                RETURNING track_id""")
        added = cur.fetchall()
        merged["listens"] = len(added)
        merged["listens_replaced"] = len(replaced)
        merged["stats"] = refresh_play_stats(cur, sorted({str(r[0]) for r in added + replaced}))
        with conn.cursor(cursor_factory=RealDictCursor) as dcur:
            merged["imported_cards"] = rebuild_imported_sessions(dcur)
        cur.execute(f"""SELECT count(*), count(DISTINCT track_id) FROM {SCRATCH}.listening_history s
                         WHERE NOT EXISTS (SELECT 1 FROM tracks t WHERE t.id = s.track_id)""")
        waiting["listens"], waiting["tracks"] = (int(v) for v in cur.fetchone())

        # --- demo plays by track: the one full demo stream of a track is spent
        # on whichever machine heard it first, so the earlier listen wins.
        merged["demo_plays"] = run("""
            INSERT INTO demo_plays (track_id, provider, played_at)
            SELECT s.track_id, s.provider, s.played_at FROM _S_.demo_plays s
             WHERE EXISTS (SELECT 1 FROM tracks t WHERE t.id = s.track_id)
            ON CONFLICT (track_id) DO UPDATE
                    SET played_at = EXCLUDED.played_at, provider = EXCLUDED.provider
                  WHERE EXCLUDED.played_at < demo_plays.played_at""")
        run("""SELECT count(*) FROM _S_.demo_plays s
                WHERE NOT EXISTS (SELECT 1 FROM tracks t WHERE t.id = s.track_id)""")
        waiting["demo_plays"] = int(cur.fetchone()[0])

        # --- what the owner withholds from serving, by track and kind: his
        # word to a rightholder (TERMS.md clause 8) holds on the machine he
        # moved to. A row here keeps its own note and time.
        merged["withheld"] = run("""
            INSERT INTO withheld_records (track_id, kind, note, withheld_at)
            SELECT s.track_id, s.kind, s.note, s.withheld_at FROM _S_.withheld_records s
             WHERE EXISTS (SELECT 1 FROM tracks t WHERE t.id = s.track_id)
            ON CONFLICT (track_id, kind) DO NOTHING""")
        run("""SELECT count(*) FROM _S_.withheld_records s
                WHERE NOT EXISTS (SELECT 1 FROM tracks t WHERE t.id = s.track_id)""")
        waiting["withheld"] = int(cur.fetchone()[0])

        # --- listening sessions by id: closed ones whose tracks are all known
        # here (an open one is the other machine's live queue; a partial card
        # would never be completed, so it waits whole). A card generated from
        # imported listens is not merged: it is a projection of those listens,
        # rebuilt here from the merged ones.
        run(f"""INSERT INTO listening_sessions (id, origin, title, subtitle, cover_id, origin_album_id,
                                                seed_media_file_id, track_count, started_at, ended_at,
                                                created_at, seed_track_id, cover_url, live_spans)
                SELECT s.id, s.origin, s.title, s.subtitle,
                       (SELECT c.id FROM covers c WHERE c.id = s.cover_id),
                       COALESCE((SELECT a.id FROM albums a WHERE a.id = s.origin_album_id),
                                (SELECT o.album FROM (SELECT {_ALBUM_FOR.format(slot='st')} AS album
                                                        FROM _S_.session_tracks st
                                                       WHERE st.session_id = s.id AND st.album_id = s.origin_album_id) o
                                  WHERE o.album IS NOT NULL GROUP BY o.album ORDER BY count(*) DESC, o.album LIMIT 1)),
                       {_MEDIA_FILE_FOR.format(track='s.seed_track_id')},
                       s.track_count, s.started_at, s.ended_at, s.created_at,
                       (SELECT t.id FROM tracks t WHERE t.id = s.seed_track_id), s.cover_url, s.live_spans
                  FROM _S_.listening_sessions s
                 WHERE s.ended_at IS NOT NULL AND s.source = 'sautium'
                   AND NOT EXISTS (SELECT 1 FROM _S_.session_tracks st
                                    WHERE st.session_id = s.id
                                      AND NOT EXISTS (SELECT 1 FROM tracks t WHERE t.id = st.track_id))
                ON CONFLICT DO NOTHING RETURNING id""")
        sessions = [r[0] for r in cur.fetchall()]
        merged["sessions"] = len(sessions)
        if sessions:
            run(f"""INSERT INTO session_tracks (session_id, position, media_file_id, track_id, album_id,
                                                stop_seconds)
                    SELECT st.session_id, st.position, {_MEDIA_FILE_FOR.format(track='st.track_id')},
                           st.track_id, {_ALBUM_FOR.format(slot='st')},
                           st.stop_seconds
                      FROM _S_.session_tracks st
                     WHERE st.session_id = ANY(CAST(%(ids)s AS uuid[]))
                    ON CONFLICT DO NOTHING""", {"ids": [str(s) for s in sessions]})
        # --- a session both machines hold, which a Play from Listening
        # history went on with on either (B-503): the union — this node's
        # slots as they are, then what the backup's holds besides, in its
        # order (sessions.grown_snapshot); the spans of both, the first start,
        # the last end; the stop of the later listen — the backup's, none if
        # it was heard out, where it ended later, else this node's; a mix's
        # name where this node's is the placeholder. A session this node holds
        # whole — its spans and every slot — is left as it is, so a second
        # merge changes nothing. One that is the live queue here waits for a
        # merge after its archive: its row is the one writer's
        # (playback.sessions), never held by a merge's transaction.
        theirs_more = f"""(NOT ({live_spans('l')} @> {live_spans('s')})
                          OR EXISTS (SELECT 1 FROM _S_.session_tracks st WHERE st.session_id = s.id
                                      GROUP BY st.track_id
                                     HAVING count(*) > (SELECT count(*) FROM session_tracks o
                                                         WHERE o.session_id = l.id
                                                           AND o.track_id = st.track_id)))"""
        unknown = """EXISTS (SELECT 1 FROM _S_.session_tracks st
                              WHERE st.session_id = s.id
                                AND NOT EXISTS (SELECT 1 FROM tracks t WHERE t.id = st.track_id))"""
        run(f"""SELECT s.id::text, s.ended_at > l.ended_at
                  FROM _S_.listening_sessions s JOIN listening_sessions l ON l.id = s.id
                 WHERE s.ended_at IS NOT NULL AND l.ended_at IS NOT NULL
                   AND s.source = 'sautium' AND l.source = 'sautium'
                   AND NOT {unknown} AND {theirs_more}
                 ORDER BY s.id
                   FOR UPDATE OF l""")
        grown = cur.fetchall()
        merged["sessions_grown"] = len(grown)
        if grown:
            run(f"""UPDATE listening_sessions l
                       SET live_spans = {live_spans('l')} + {live_spans('s')},
                           started_at = LEAST(l.started_at, s.started_at),
                           ended_at = GREATEST(l.ended_at, s.ended_at),
                           title = CASE WHEN l.origin = 'mix' AND l.title = 'Mix' THEN s.title ELSE l.title END
                      FROM _S_.listening_sessions s
                     WHERE s.id = l.id AND l.id = ANY(CAST(%(ids)s AS uuid[]))""",
                {"ids": [sid for sid, _later in grown]})
            with conn.cursor(cursor_factory=RealDictCursor) as dcur:
                for sid, later in grown:
                    dcur.execute(f"""SELECT st.track_id::text AS track_id,
                                            {_MEDIA_FILE_FOR.format(track='st.track_id')} AS media_file_id,
                                            (SELECT a.id::text FROM albums a WHERE a.id = st.album_id) AS album_id,
                                            st.stop_seconds
                                       FROM {SCRATCH}.session_tracks st
                                      WHERE st.session_id = %s::uuid ORDER BY st.position""", (sid,))
                    rows = dcur.fetchall()
                    stop = next(((j, float(r["stop_seconds"])) for j, r in enumerate(rows)
                                 if r["stop_seconds"] is not None), None)
                    grow_session(dcur, sid, [(r["track_id"], r["media_file_id"], r["album_id"]) for r in rows],
                                 (True, stop) if later else (False, None))
        run(f"""SELECT count(*) FROM _S_.listening_sessions s
                  LEFT JOIN listening_sessions l ON l.id = s.id
                 WHERE s.ended_at IS NOT NULL AND s.source = 'sautium' AND {unknown}
                   AND (l.id IS NULL OR (l.source = 'sautium' AND {theirs_more}))""")
        waiting["sessions"] = int(cur.fetchone()[0])

        # --- AI chats by creation time (microseconds; the tables have no
        # uuid). The agent session ids stay behind: they name a Claude Code /
        # Codex session on the other machine, and a merged conversation is
        # read here, then continued as a new one.
        progress("merging", what="chats")
        merged["chats"] = run("""
            INSERT INTO chat_sessions (title, created_at, updated_at)
            SELECT s.title, s.created_at, s.updated_at FROM _S_.chat_sessions s
             WHERE NOT EXISTS (SELECT 1 FROM chat_sessions c WHERE c.created_at = s.created_at)""")
        merged["chat_messages"] = run("""
            INSERT INTO chat_messages (session_id, role, content, tracks_data, model, filters_detected,
                                       retrieval_log, tracks_retrieved, is_not_relevant,
                                       feedback_comment, feedback_at, created_at, blocks_data, ended)
            SELECT c.id, m.role, m.content, m.tracks_data, m.model, m.filters_detected,
                   m.retrieval_log, m.tracks_retrieved, m.is_not_relevant, m.feedback_comment,
                   m.feedback_at, m.created_at, m.blocks_data, m.ended
              FROM _S_.chat_messages m
              JOIN _S_.chat_sessions s ON s.id = m.session_id
              JOIN chat_sessions c ON c.created_at = s.created_at
             WHERE NOT EXISTS (SELECT 1 FROM chat_messages x
                                WHERE x.session_id = c.id AND x.created_at = m.created_at
                                  AND x.role = m.role)""")

        # --- gear: the catalogue rows the owner's chain needs (deterministic
        # ids — the same model on two nodes is one row), then the chain and
        # the pair notes. Research columns of a model already here are its own.
        progress("merging", what="gear")
        _whole_rows(cur, "gear_brands")
        _whole_rows(cur, "gear_models",
                    where=sql.SQL("EXISTS (SELECT 1 FROM gear_brands b WHERE b.id = s.brand_id)"))
        merged["gear"] = _whole_rows(
            cur, "user_gear",
            where=sql.SQL("EXISTS (SELECT 1 FROM gear_models g WHERE g.id = s.gear_model_id)"))
        merged["pair_notes"] = _whole_rows(
            cur, "gear_pair_notes",
            where=sql.SQL("EXISTS (SELECT 1 FROM gear_models g WHERE g.id = s.model_a) "
                          "AND EXISTS (SELECT 1 FROM gear_models g WHERE g.id = s.model_b)"))

        # --- the profile: one row on both sides; what is empty here fills in.
        merged["profile"] = run("""
            UPDATE user_profile p
               SET display_name = COALESCE(NULLIF(p.display_name, ''), s.display_name),
                   city = COALESCE(NULLIF(p.city, ''), s.city),
                   bio = COALESCE(NULLIF(p.bio, ''), s.bio),
                   country = COALESCE(p.country, s.country),
                   avatar_cover_id = COALESCE(p.avatar_cover_id,
                                              (SELECT c.id FROM covers c WHERE c.id = s.avatar_cover_id))
              FROM _S_.user_profile s
             WHERE p.id = 1 AND s.id = 1
               AND ROW(p.display_name, p.city, p.bio, p.country, p.avatar_cover_id) IS DISTINCT FROM
                   ROW(COALESCE(NULLIF(p.display_name, ''), s.display_name),
                       COALESCE(NULLIF(p.city, ''), s.city),
                       COALESCE(NULLIF(p.bio, ''), s.bio),
                       COALESCE(p.country, s.country),
                       COALESCE(p.avatar_cover_id,
                                (SELECT c.id FROM covers c WHERE c.id = s.avatar_cover_id)))""")

        # --- the identity registry and bans: a ban on either side is a ban.
        progress("merging", what="identities")
        merged["identities"] = _whole_rows(cur, "p2p_identities")
        merged["bans"] = run("""
            INSERT INTO p2p_node_bans (pubkey, addr, reason, created_at)
            SELECT s.pubkey, s.addr, s.reason, s.created_at FROM _S_.p2p_node_bans s
             WHERE NOT EXISTS (SELECT 1 FROM p2p_node_bans b
                                WHERE b.pubkey IS NOT DISTINCT FROM s.pubkey
                                  AND b.addr IS NOT DISTINCT FROM s.addr)""")

        # --- witness records, insert only: a sighting this node already
        # holds keeps its row — evidence is never replaced, even by the other
        # machine's earlier record of it. Never the dump's id: a collision
        # with a live one would drop the row silently. As witness.record()
        # would: no sighting of a key refused here, nor one a key refused here
        # delivered (identity_registry.REFUSED_SQL, on the bans and the
        # registry as merged above), none of this node's own keys. A
        # row the other machine had not signed yet comes only from a backup
        # of this very key — signed here by another, the statement would not
        # be the key's that saw it.
        refused = (f"NOT {REFUSED_SQL.format(key='s.subject')} "
                   f"AND (s.via IS NULL OR NOT {REFUSED_SQL.format(key='s.via')}) ")
        merged["witness"] = _whole_rows(cur, "p2p_witness", exclude=("id",), where=sql.SQL(
            refused + "AND s.subject <> ALL({own}::text[]) "
            "AND (s.signature IS NOT NULL OR {same})").format(
            own=sql.Literal([k.lower() for k in own_keys]), same=sql.Literal(same_key)))

        # --- comparisons by ear (AB-1): the person's sittings and their duels,
        # by the HQPlayer they were made on — this node's row of it, the one
        # that reports the same name and product about itself, else — where
        # either side never heard HQPlayer name itself — the one under the same
        # label (two that name themselves apart are two boxes) — and when each began. A sitting still going,
        # or one whose HQPlayer has no row here, is not merged; a merged one
        # owes this HQPlayer no put-back.
        progress("merging", what="comparisons")
        run("""CREATE TEMP TABLE _ab_map ON COMMIT DROP AS
               SELECT s.id AS old_id,
                      (SELECT e.id FROM hqp_endpoints e
                        WHERE (se.hqp_name IS NOT NULL AND e.hqp_name = se.hqp_name
                               AND e.product IS NOT DISTINCT FROM se.product)
                           OR (e.name = se.name AND (se.hqp_name IS NULL OR e.hqp_name IS NULL))
                        ORDER BY (se.hqp_name IS NOT NULL AND e.hqp_name = se.hqp_name) DESC, e.id
                        LIMIT 1) AS endpoint_id
                 FROM _S_.hqp_ab_sittings s
                 JOIN _S_.hqp_endpoints se ON se.id = s.hqp_endpoint_id
                WHERE s.ended IS NOT NULL""")
        waiting["comparisons"] = run("SELECT 1 FROM _ab_map WHERE endpoint_id IS NULL")
        merged["comparisons"] = run("""
            INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                         track_id, from_s, length_s, lead_s, silence_s, tolerance_s,
                                         slipped, learn_plays, before_filter_nx, before_filter_1x,
                                         before_volume, muted_to, champion, picked, started_at,
                                         ended_at, ended, owed, fresh)
            SELECT m.endpoint_id, s.engine, s.mode, s.slot, s.fractional, s.form,
                   (SELECT t.id FROM tracks t WHERE t.id = s.track_id), s.from_s, s.length_s,
                   s.lead_s, s.silence_s, s.tolerance_s, s.slipped, s.learn_plays,
                   s.before_filter_nx, s.before_filter_1x, s.before_volume, s.muted_to,
                   s.champion, s.picked, s.started_at, s.ended_at, s.ended, FALSE, s.fresh
              FROM _S_.hqp_ab_sittings s JOIN _ab_map m ON m.old_id = s.id
             WHERE m.endpoint_id IS NOT NULL
            ON CONFLICT (hqp_endpoint_id, started_at) DO NOTHING""")
        merged["duels"] = run("""
            INSERT INTO hqp_ab_duels (sitting_id, n, first_name, second_name, answer, axis,
                                      check_step, counted, swapped, silence_s, replays_first,
                                      replays_second, gap_first_s, gap_second_s, second_first,
                                      answered_at)
            SELECT n.id, d.n, d.first_name, d.second_name, d.answer, d.axis, d.check_step,
                   d.counted, d.swapped, d.silence_s, d.replays_first, d.replays_second,
                   d.gap_first_s, d.gap_second_s, d.second_first, d.answered_at
              FROM _S_.hqp_ab_duels d
              JOIN _S_.hqp_ab_sittings s ON s.id = d.sitting_id
              JOIN _ab_map m ON m.old_id = s.id
              JOIN hqp_ab_sittings n ON n.hqp_endpoint_id = m.endpoint_id
                                    AND n.started_at = s.started_at
            ON CONFLICT DO NOTHING""")
        merged["slips"] = run("""
            INSERT INTO hqp_ab_slips (sitting_id, n, filter, cause, warm, slipped_at)
            SELECT n.id, x.n, x.filter, x.cause, x.warm, x.slipped_at
              FROM _S_.hqp_ab_slips x
              JOIN _S_.hqp_ab_sittings s ON s.id = x.sitting_id
              JOIN _ab_map m ON m.old_id = s.id
              JOIN hqp_ab_sittings n ON n.hqp_endpoint_id = m.endpoint_id
                                    AND n.started_at = s.started_at
            ON CONFLICT DO NOTHING""")

        # --- preferences: the allowlist, missing keys only.
        merged["settings"] = run("""
            INSERT INTO user_settings (key, value, updated_at)
            SELECT s.key, s.value, s.updated_at FROM _S_.user_settings s
             WHERE s.key = ANY(%(allow)s)
            ON CONFLICT DO NOTHING""", {"allow": sorted(SETTINGS_ALLOWLIST)})
        # A backend's sharing switch is moved by this event alone
        # (routers/sync), a launcher's at once by it: sent at the commit, a
        # rollback sends none. The quiet hours merged are the backend's to
        # resolve again, and the dumps' window that follows them, and the
        # wait after the music
        run("NOTIFY sautium_sharing")
        run("NOTIFY sautium_hours")
    return {"merged": merged, "waiting": waiting}


# ---------------------------------------------------------------------------
# The whole thing
# ---------------------------------------------------------------------------

def merge_backup(path: Path, *, target: nb.PgTarget, seeds: List[bytes],
                 previous: List[str], identity_dir: Optional[Path] = None,
                 progress: Optional[ProgressFn] = None, cancel: Optional[threading.Event] = None,
                 dry_run: bool = False) -> dict:
    """Insist `path` is this account's — `seeds` the node's (its live key's
    first, then its retired keys': node_backup.seeds_held), `previous` the
    public keys it retired — open it with the seed of its key, load the life
    tables into the scratch schema and union them in — one transaction,
    committed unless `dry_run` (which reports the same counts and changes
    nothing). Returns {"merged", "waiting", "loaded", "manifest", "dry_run"}."""
    progress = progress or (lambda *_a, **_k: None)
    cancel = cancel or threading.Event()
    lock = threading.Lock()

    def report(phase: str, **fields) -> None:
        with lock:                                   # two threads speak; one line at a time
            progress(phase, **fields)

    pubkey = nb.seed_pubkey(seeds[0])
    file_size = path.stat().st_size
    with open(path, "rb") as fp:
        reader = nb.BackupReader(fp)
        check_same_account({"node": reader.node}, pubkey=pubkey, previous=previous)
        report("unlocking")
        reader.unlock_with_seeds(seeds)
        manifest = reader.read_manifest()
        nb.check_compatible(manifest)
        # Every life table, those the backup predates included: pg_restore
        # selects nothing for them, and load_scratch makes them empty.
        tables = list(LIFE_TABLES)
        conn = target.connect()
        conn.autocommit = False
        try:
            report("reading", bytes=reader.bytes_read, total=file_size)
            loaded, identity = load_scratch(reader, target, conn, tables=tables, progress=report,
                                            cancel=cancel, file_size=file_size)
            if cancel.is_set():
                raise nb.Cancelled("merge cancelled")
            backup_key = str((manifest.get("node") or {}).get("pubkey") or "").lower()
            result = merge_life(conn, progress=report, own_keys=[pubkey, *previous],
                                same_key=backup_key == pubkey.lower())
            with conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(SCRATCH)))
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
    result["merged"]["rotations"] = 0 if dry_run else nb.merge_archive(identity_dir, identity)
    result.update(loaded=loaded, manifest=manifest, dry_run=dry_run)
    logger.info("%s of %s's backup from %s: %s; waiting %s",
                "dry run" if dry_run else "merge", manifest["node"]["username"],
                manifest["created_at"], result["merged"], result["waiting"])
    return result
