"""The life-data merge (backend/life_merge.py, BACKUP.md Product C).

The pure parts run anywhere: pg_restore's script split into COPY blocks, the
same-account rule (the rotation-archive union is node_backup.merge_archive,
tests/test_node_backup.py). The merge itself is the
acceptance case from the design — two clones with divergent histories merge
to the union in either order and `local_play_stats` recomputes to the same
numbers — and runs against a real PostgreSQL (the backend container's: two
throwaway databases built from the migrations), skipped where there is none.
"""

import io
import os
import select
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from desktop import node_backup as nb

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

life_merge = pytest.importorskip("life_merge")
psycopg2 = pytest.importorskip("psycopg2")

SCRIPT = (
    b"--\n-- PostgreSQL database dump\n--\n\n\\restrict abc\n\nSET client_encoding = 'UTF8';\n"
    b"SELECT pg_catalog.set_config('search_path', '', false);\n\n"
    b"--\n-- Data for Name: friend_rights; Type: TABLE DATA; Schema: public; Owner: musicai\n--\n\n"
    b"COPY public.friend_rights (friend_id, p2p_right) FROM stdin;\n"
    b"1\tcan_message\n2\tcan_search\n\\.\n\n\n"
    b'COPY public.session_tracks (session_id, "position", media_file_id, track_id, album_id) FROM stdin;\n'
    b"\\.\n\n"
    b"SELECT pg_catalog.setval('public.friends_id_seq', 2, true);\n\n"
    b"COPY public.user_settings (key, value, updated_at) FROM stdin;\n"
    b'a.b\t"x\\\\.y"\t2026-01-01 00:00:00+00\n\\.\n\n\\unrestrict abc\n'
)


def test_copy_blocks_split_the_script_and_drain_what_is_skipped():
    seen = []
    for table, columns, data in life_merge.copy_blocks(io.BytesIO(SCRIPT)):
        if table == "friend_rights":
            body = data.read()
            assert body == b"1\tcan_message\n2\tcan_search\n" and data.read() == b""
        seen.append((table, columns, data.rows if table == "friend_rights" else None))
    assert seen == [("friend_rights", ["friend_id", "p2p_right"], 2),
                    ("session_tracks", ["session_id", "position", "media_file_id", "track_id", "album_id"], None),
                    ("user_settings", ["key", "value", "updated_at"], None)]


def test_copy_blocks_accept_crlf_and_refuse_a_cut_block():
    crlf = SCRIPT.replace(b"\n", b"\r\n")
    rows = {t: d.read() for t, _c, d in life_merge.copy_blocks(io.BytesIO(crlf))}
    assert rows["friend_rights"] == b"1\tcan_message\n2\tcan_search\n"
    assert rows["user_settings"] == b'a.b\t"x\\\\.y"\t2026-01-01 00:00:00+00\n'
    cut = SCRIPT[:SCRIPT.index(b"2\tcan_search")]
    with pytest.raises(nb.BackupError, match="inside a COPY block"):
        for _t, _c, data in life_merge.copy_blocks(io.BytesIO(cut)):
            data.read()


def test_same_account_rule():
    own, old, other = "ab" * 32, "cd" * 32, "ef" * 32
    life_merge.check_same_account({"node": {"pubkey": own.upper()}}, pubkey=own, previous=[])
    life_merge.check_same_account({"node": {"pubkey": old}}, pubkey=own, previous=[old])
    with pytest.raises(nb.Refused, match="another identity"):
        life_merge.check_same_account({"node": {"pubkey": other, "username": "x"}}, pubkey=own, previous=[old])
    with pytest.raises(nb.Refused):
        life_merge.check_same_account({"node": {}}, pubkey=own, previous=[])


# ---------------------------------------------------------------------------
# The acceptance case, on a real cluster
# ---------------------------------------------------------------------------

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
# Throwaway identities: the account's key, and another's
SEED, USER = bytes(range(32)), "vale"
PUB = nb.seed_pubkey(SEED)
OTHER_SEED = bytes(range(32, 64))
T0 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
T1, T2, T3, T4 = (uuid.UUID(int=n) for n in (1, 2, 3, 4))
S1, S2, S3, S4 = (uuid.UUID(int=n) for n in (11, 12, 13, 14))
F1, F2, F3 = "11" * 32, "22" * 32, "33" * 32
TK1, GB1, GM1 = uuid.UUID(int=21), uuid.UUID(int=31), uuid.UUID(int=32)
M0, M1, M2 = (uuid.UUID(int=n) for n in (41, 42, 43))


def _target(dbname: str) -> nb.PgTarget:
    return nb.PgTarget(dbname=dbname, pg_bin=Path(os.environ["PG_BIN"]) if os.environ.get("PG_BIN") else None,
                       **PG)


@pytest.fixture(scope="module")
def clones():
    """Two databases built from the migrations — 'a' and 'b' — dropped after."""
    try:
        admin = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the merge test: {e}")
    admin.autocommit = True
    from desktop import db_init
    names = {"a": "sautium_merge_test_a", "b": "sautium_merge_test_b"}
    targets = {}
    for key, name in names.items():
        nb._drop_database(admin, name)
        with admin.cursor() as cur:
            cur.execute(f"CREATE DATABASE {name}")
        conn = psycopg2.connect(dbname=name, **PG)
        db_init.apply_migrations(conn)
        conn.commit()
        conn.close()
        targets[key] = _target(name)
    yield targets
    for name in names.values():
        nb._drop_database(admin, name)
    admin.close()


def _exec(target, statements):
    conn = target.connect()
    try:
        with conn.cursor() as cur:
            for stmt, params in statements:
                cur.execute(stmt, params)
        conn.commit()
    finally:
        conn.close()


def _rows(target, query, params=None):
    conn = target.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall()
    finally:
        conn.close()


def _listen(track, at, *, completed, dur, pct):
    return ("INSERT INTO listening_history (track_id, started_at, ended_at, duration_listened, "
            "percent_listened, completed, skipped) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (str(track), at, at + timedelta(seconds=dur), dur, pct, completed, not completed))


def _demo(track, at, provider="youtube"):
    return ("INSERT INTO demo_plays (track_id, provider, played_at) VALUES (%s, %s, %s)",
            (str(track), provider, at))


def _session(sid, *, ended, tracks, origin="album", title="X"):
    out = [("INSERT INTO listening_sessions (id, origin, title, track_count, started_at, ended_at) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (str(sid), origin, title, len(tracks), T0, T0 + timedelta(hours=1) if ended else None))]
    for pos, track in enumerate(tracks):
        out.append(("INSERT INTO session_tracks (session_id, position, track_id) VALUES (%s, %s, %s)",
                    (str(sid), pos, str(track))))
    return out


def _friend(pub, code, *, blocked=False, token=None):
    return ("INSERT INTO friends (username, public_key_hex, invite_code, is_blocked, source_token_id) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id", (code, pub, code, blocked, str(token) if token else None))


def _seed(clones):
    a, b = clones["a"], clones["b"]
    tracks = lambda ids: [("INSERT INTO tracks (id, title) VALUES (%s, %s)", (str(t), f"t{t.int}")) for t in ids]
    stats = ("INSERT INTO local_play_stats (track_id) SELECT DISTINCT track_id FROM listening_history "
             "ON CONFLICT DO NOTHING", None)
    from play_stats import PLAY_STATS_SQL

    def refresh(target):
        ids = [r[0] for r in _rows(target, "SELECT DISTINCT track_id::text FROM listening_history")]
        _exec(target, [(PLAY_STATS_SQL, {"ids": ids})])

    _exec(a, tracks([T1, T2, T3]) + [
        _listen(T1, T0, completed=True, dur=200, pct=100),
        _listen(T2, T0 + timedelta(minutes=5), completed=False, dur=10, pct=5),
        _listen(T1, T0 + timedelta(hours=2), completed=True, dur=180, pct=90),
        _demo(T1, T0 + timedelta(hours=2)),
    ] + _session(S4, ended=True, tracks=[T2]) + [
        _friend(F1, "inv1"), _friend(F2, "inv2", blocked=True),
        ("INSERT INTO friend_rights (friend_id, p2p_right) SELECT id, 'can_message' FROM friends "
         "WHERE public_key_hex = %s", (F1,)),
        ("INSERT INTO p2p_messages (friend_id, direction, content, timestamp, message_uuid) "
         "SELECT id, 'in', 'hey', %s, %s FROM friends WHERE public_key_hex = %s", (T0, str(M0), F1)),
        ("INSERT INTO user_settings (key, value) VALUES ('sync.carry_limit', '100'), "
         "('discovery.phantom_layer', 'true')", None),
    ])
    _exec(b, tracks([T1, T2, T3, T4]) + [
        _listen(T2, T0 + timedelta(minutes=5), completed=False, dur=10, pct=5),
        _listen(T3, T0 + timedelta(hours=1), completed=True, dur=300, pct=100),
        _listen(T4, T0 + timedelta(hours=1, minutes=10), completed=True, dur=100, pct=100),
        _listen(T1, T0 + timedelta(hours=3), completed=False, dur=20, pct=10),
        _demo(T1, T0 + timedelta(hours=1)), _demo(T3, T0 + timedelta(hours=1)), _demo(T4, T0),
    ] + _session(S1, ended=True, tracks=[T1, T3]) + _session(S2, ended=False, tracks=[T2], origin="mix")
      + _session(S3, ended=True, tracks=[T4]) + [
        ("INSERT INTO invite_tokens (id, label, max_uses, use_count, created_at) VALUES (%s, 'friends', 5, 1, %s)",
         (str(TK1), T0)),
        ("INSERT INTO sent_invites (to_email, sent_at) VALUES ('a@b.c', %s)", (T0,)),
        _friend(F1, "inv1"), _friend(F2, "inv2"), _friend(F3, "inv3", token=TK1),
        ("INSERT INTO friend_rights (friend_id, p2p_right) SELECT id, r FROM friends, "
         "unnest(ARRAY['can_message', 'can_search']::p2p_right[]) r WHERE public_key_hex = %s", (F1,)),
        ("INSERT INTO p2p_messages (friend_id, direction, content, timestamp, message_uuid) "
         "SELECT id, 'in', 'hey', %s, %s FROM friends WHERE public_key_hex = %s", (T0, str(M0), F1)),
        ("INSERT INTO p2p_messages (friend_id, direction, content, timestamp, message_uuid) "
         "SELECT id, 'in', 'hi', %s, %s FROM friends WHERE public_key_hex = %s", (T0, str(M1), F3)),
        ("INSERT INTO p2p_messages (friend_id, direction, content, timestamp, message_uuid) "
         "SELECT id, 'out', 'hello', %s, %s FROM friends WHERE public_key_hex = %s",
         (T0 + timedelta(minutes=1), str(M2), F3)),
        ("INSERT INTO chat_sessions (title, created_at, claude_session_id) VALUES ('chat', %s, 'sess-on-b') "
         "RETURNING id", (T0,)),
        ("INSERT INTO chat_messages (session_id, role, content, created_at) "
         "SELECT id, 'user', 'hi', %s FROM chat_sessions", (T0,)),
        ("INSERT INTO chat_messages (session_id, role, content, created_at) "
         "SELECT id, 'assistant', 'hello', %s FROM chat_sessions", (T0 + timedelta(seconds=5),)),
        ("INSERT INTO gear_brands (id, name) VALUES (%s, 'Meze')", (str(GB1),)),
        ("INSERT INTO gear_models (id, brand_id, model, category) VALUES (%s, %s, 'Elite', 'headphones')",
         (str(GM1), str(GB1))),
        ("INSERT INTO user_gear (gear_model_id, notes) VALUES (%s, 'daily')", (str(GM1),)),
        ("UPDATE user_profile SET display_name = 'Vale', city = 'Kyiv' WHERE id = 1", None),
        ("INSERT INTO p2p_identities (pubkey, cert_v, method, issued_at, difficulty, params_version, "
         "issuer, cert_sig, status, first_seen_at, last_seen_at, contacts) "
         "VALUES (%s, 1, 'pow', %s, 10, 1, 'worker', 'sig', 'verified', %s, %s, 3)",
         ("44" * 32, T0, T0, T0)),
        ("INSERT INTO p2p_node_bans (pubkey, reason) VALUES (%s, 'spam')", ("55" * 32,)),
        ("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', 'false'), "
         "('hqplayer.host', '\"x\"'), ('sync.last_at', '\"2026-09-01\"')", None),
    ])
    for t in (a, b):
        _exec(t, [stats])
        refresh(t)


def _backup(target, out_dir: Path, seed: bytes = SEED) -> Path:
    return nb.create_backup(out_dir, target=target, seed=seed, username=USER)["path"]


def _merge(path: Path, target, **kw) -> dict:
    return life_merge.merge_backup(path, target=target, seeds=[SEED], previous=[], **kw)


def _stats(target):
    return {r[0]: r[1:] for r in _rows(
        target, "SELECT track_id::text, play_count, skip_count, total_listen_time, avg_percent_listened, "
                "last_played_at FROM local_play_stats ORDER BY 1")}


def _friends(target):
    return {r[0]: r[1:] for r in _rows(target, """
        SELECT f.public_key_hex, f.is_blocked, f.source_token_id::text,
               (SELECT array_agg(p2p_right::text ORDER BY p2p_right) FROM friend_rights r WHERE r.friend_id = f.id),
               (SELECT array_agg(message_uuid::text ORDER BY message_uuid) FROM p2p_messages m WHERE m.friend_id = f.id)
          FROM friends f ORDER BY 1""")}


def _settings(target):
    return {r[0]: r[1] for r in _rows(target, "SELECT key, value FROM user_settings")}


def test_two_clones_merge_to_the_union_in_either_order(clones, tmp_path):
    a, b = clones["a"], clones["b"]
    _seed(clones)
    file_a, file_b = _backup(a, tmp_path / "a"), _backup(b, tmp_path / "b")

    # Not this account: refused before anything is read into the database —
    # in the merge's words, and no password is asked for it
    with pytest.raises(nb.Refused, match="the merge takes this account's own backups only"):
        life_merge.merge_backup(file_b, target=a, seeds=[OTHER_SEED], previous=[])
    # One of its retired keys whose seed the node no longer holds: no key here opens it
    with pytest.raises(nb.Refused, match="holds no key of it"):
        life_merge.merge_backup(file_b, target=a, seeds=[OTHER_SEED], previous=[PUB])

    # The backend's sharing switch follows a merge by its NOTIFY, sent in
    # the merge's transaction: at the commit, never at a dry run's rollback
    heard = a.connect()
    heard.autocommit = True
    with heard.cursor() as cur:
        cur.execute("LISTEN sautium_sharing")
        cur.execute("LISTEN sautium_hours")
        cur.execute("LISTEN sautium_merge_test_end")

    # A dry run reports the merge and leaves the database as it was.
    plan = _merge(file_b, a, dry_run=True)
    assert plan["dry_run"] and _rows(a, "SELECT count(*) FROM listening_history")[0][0] == 3
    assert _rows(a, "SELECT count(*) FROM pg_namespace WHERE nspname = %s", (life_merge.SCRATCH,))[0][0] == 0

    events = []
    got = _merge(file_b, a, progress=lambda phase, **f: events.append(phase))
    _exec(a, [("NOTIFY sautium_merge_test_end", None)])
    try:
        said = []
        while "sautium_merge_test_end" not in said:     # delivered in commit order
            assert select.select([heard], [], [], 10)[0], "no NOTIFY within 10 s"
            heard.poll()
            said += [n.channel for n in heard.notifies]
            heard.notifies.clear()
    finally:
        heard.close()
    assert said == ["sautium_sharing", "sautium_hours", "sautium_merge_test_end"]
    assert {e for e in events} >= {"unlocking", "reading", "loading", "merging"}
    assert got["merged"] == plan["merged"]
    m = got["merged"]
    assert (m["listens"], m["sessions"], m["friends"], m["rights"], m["messages"]) == (2, 1, 1, 1, 2)
    assert (m["chats"], m["chat_messages"], m["gear"], m["identities"], m["bans"]) == (1, 2, 1, 1, 1)
    # (the sent invite from before invite ids stays behind: it matches no acceptance)
    assert (m["tokens"], m["invites"], m["settings"], m["profile"], m["rotations"]) == (1, 0, 0, 1, 0)
    assert m["demo_plays"] == 2                          # T3 new, T1 spent earlier on B
    assert got["waiting"] == {"listens": 1, "tracks": 1, "sessions": 1, "demo_plays": 1, "withheld": 0,
                              "comparisons": 0}  # T4 is unknown to A

    got_b = _merge(file_a, b)
    mb = got_b["merged"]
    assert (mb["listens"], mb["sessions"], mb["friends"], mb["rights"], mb["messages"]) == (2, 1, 0, 0, 0)
    assert (mb["settings"], mb["profile"]) == (1, 0)                          # carry_limit; profile was set
    assert mb["demo_plays"] == 0                         # A's T1 demo is later: B keeps its own
    assert got_b["waiting"] == {"listens": 0, "tracks": 0, "sessions": 0, "demo_plays": 0, "withheld": 0,
                                "comparisons": 0}

    # The union, on what both know; stats recomputed to the same numbers.
    hist = lambda t: set(_rows(t, "SELECT track_id::text, started_at, completed FROM listening_history"))
    both = {str(t) for t in (T1, T2, T3)}
    assert {h for h in hist(a)} == {h for h in hist(b) if h[0] in both}
    assert len(hist(a)) == 5 and len(hist(b)) == 6
    sa, sb = _stats(a), _stats(b)
    assert set(sa) == both and set(sb) == both | {str(T4)}
    assert all(sa[t] == sb[t] for t in both)
    assert sa[str(T1)][:2] == (2, 1) and sa[str(T1)][2] == 380 and sa[str(T2)][:2] == (0, 1)
    assert sa[str(T1)][4] == T0 + timedelta(hours=2, seconds=180)             # last COMPLETED listen
    demos = lambda t: dict(_rows(t, "SELECT track_id::text, played_at FROM demo_plays"))
    assert demos(a) == {str(T1): T0 + timedelta(hours=1), str(T3): T0 + timedelta(hours=1)}
    assert demos(b) == {**demos(a), str(T4): T0}

    # Sessions: the closed, fully known one came over; the open one and the
    # one naming T4 did not; the other way every session of A is in B.
    sess = lambda t: {r[0] for r in _rows(t, "SELECT id::text FROM listening_sessions")}
    assert sess(a) == {str(S4), str(S1)} and sess(b) == {str(S1), str(S2), str(S3), str(S4)}
    assert _rows(a, "SELECT array_agg(track_id::text ORDER BY position) FROM session_tracks WHERE session_id = %s",
                 (str(S1),))[0][0] == [str(T1), str(T3)]

    # Friends: rights unioned, blocked on either side, F3 with its token and messages, M0 once.
    fa, fb = _friends(a), _friends(b)
    assert fa == fb
    assert fa[F1] == (False, None, ["can_message", "can_search"], [str(M0)])
    assert fa[F2][0] is True
    assert fa[F3] == (False, str(TK1), None, sorted([str(M1), str(M2)]))
    assert _rows(a, "SELECT use_count FROM invite_tokens WHERE id = %s", (str(TK1),))[0][0] == 1

    # Chats: copied without the other machine's agent session id.
    assert _rows(a, "SELECT title, claude_session_id, (SELECT count(*) FROM chat_messages) FROM chat_sessions") \
        == [("chat", None, 2)]
    assert _rows(a, "SELECT g.notes, b.name FROM user_gear g JOIN gear_models m ON m.id = g.gear_model_id "
                    "JOIN gear_brands b ON b.id = m.brand_id") == [("daily", "Meze")]
    assert _rows(a, "SELECT display_name, city FROM user_profile") == [("Vale", "Kyiv")]
    assert _rows(a, "SELECT count(*) FROM p2p_identities")[0][0] == 1
    assert _rows(a, "SELECT reason FROM p2p_node_bans") == [("spam",)]

    # Settings: the allowlist only, and a key already set here wins.
    assert _settings(a) == {"sync.carry_limit": 100, "discovery.phantom_layer": True}
    assert _settings(b) == {"sync.carry_limit": 100, "discovery.phantom_layer": False,
                            "hqplayer.host": "x", "sync.last_at": "2026-09-01"}

    # A second merge of the same file changes nothing.
    again = _merge(file_b, a)
    assert not any(again["merged"].values()), again["merged"]
    assert again["waiting"] == got["waiting"]
    assert _stats(a) == sa and _friends(a) == fa and len(hist(a)) == 5 and len(demos(a)) == 2


def test_sent_invites_merge_by_their_id_and_a_bound_contact_keeps_its_key(clones, tmp_path):
    """After the union case: invites by their id (taken on either side is
    taken; one from before ids stays behind), a pending contact bound to a
    key's fingerprint resolved only by that key, one waiting on both sides
    bound as the backup's is, a message's sender signature carried."""
    import hashlib
    a, b = clones["a"], clones["b"]
    inv1, inv2 = uuid.UUID(int=51), uuid.UUID(int=52)
    f5, f6, f7, f8, f9, f10 = "66" * 32, "77" * 32, "88" * 32, "99" * 32, "aa" * 32, "bb" * 32
    fp = lambda key: hashlib.sha256(bytes.fromhex(key)).digest()[:16]
    m5 = uuid.UUID(int=53)
    _exec(a, [
        ("INSERT INTO sent_invites (to_email, sent_at, invite_id) VALUES ('p@b.c', %s, %s), ('q@b.c', %s, %s)",
         (T0, str(inv1), T0, str(inv2))),
        ("INSERT INTO friends (username, public_key_hex, invite_code, key_fingerprint) "
         "VALUES ('inv5', 'pending:inv5', 'inv5', %s), ('inv7', 'pending:inv7', 'inv7', %s),"
         " ('inv8', 'pending:inv8', 'inv8', NULL), ('inv9', 'pending:inv9', 'inv9', %s),"
         " ('inv11', 'pending:inv11', 'inv11', %s)", (fp(f5), fp(f7), fp(f9), fp(f10))),
    ])
    _exec(b, [
        ("INSERT INTO sent_invites (to_email, sent_at, invite_id, taken_at) VALUES ('p@b.c', %s, %s, %s)",
         (T0, str(inv1), T0 + timedelta(hours=1))),
        ("INSERT INTO sent_invites (to_email, sent_at) VALUES ('old@b.c', %s)", (T0,)),
        _friend(f6, "inv5"), _friend(f7, "inv7"),
        ("INSERT INTO friends (username, public_key_hex, invite_code, key_fingerprint) "
         "VALUES ('inv8', 'pending:inv8', 'inv8', %s), ('inv9', 'pending:inv9', 'inv9', %s)", (fp(f8), fp(f10))),
        ("INSERT INTO friends (username, public_key_hex, invite_code, key_fingerprint, accepted_invite_id) "
         "VALUES ('inv10', 'pending:inv10', 'inv10', %s, %s), ('inv11', 'pending:inv11', 'inv11', %s, %s)",
         (fp(f10), str(uuid.UUID(int=54)), fp(f10), str(uuid.UUID(int=55)))),
        ("INSERT INTO p2p_messages (friend_id, direction, content, timestamp, message_uuid, sender_sig, sent_at) "
         "SELECT id, 'in', 'signed', %s, %s, %s, %s FROM friends WHERE public_key_hex = %s",
         (T0, str(m5), b"\x01" * 64, T0 - timedelta(seconds=3), f7)),
    ])
    got = _merge(_backup(b, tmp_path / "b2"), a)
    assert got["merged"]["invites"] == 0                             # inv1 is here; the old one stays behind
    assert dict(_rows(a, "SELECT invite_id::text, taken_at IS NOT NULL FROM sent_invites WHERE invite_id IS NOT NULL")) \
        == {str(inv1): True, str(inv2): False}
    assert _rows(a, "SELECT count(*) FROM sent_invites WHERE to_email = 'old@b.c'")[0][0] == 0
    # inv5 waits for f5's key: f6 on the other side does not bind it; inv7's is f7
    assert _rows(a, "SELECT public_key_hex FROM friends WHERE invite_code = 'inv5'") == [("pending:inv5",)]
    assert _rows(a, "SELECT public_key_hex FROM friends WHERE invite_code = 'inv7'") == [(f7,)]
    [(bound,)] = _rows(a, "SELECT key_fingerprint FROM friends WHERE invite_code = 'inv8'")
    assert bytes(bound) == fp(f8)                                      # waiting on both sides: the backup's key
    [(bound,)] = _rows(a, "SELECT key_fingerprint FROM friends WHERE invite_code = 'inv9'")
    assert bytes(bound) == fp(f9)                                      # bound on both sides: this node's
    assert _rows(a, "SELECT accepted_invite_id::text FROM friends WHERE invite_code = 'inv10'") == [
        (str(uuid.UUID(int=54)),)]                                     # a contact's nudge comes with it
    assert _rows(a, "SELECT accepted_invite_id::text FROM friends WHERE invite_code = 'inv11'") == [
        (str(uuid.UUID(int=55)),)]                                     # waiting on both sides for one key, too
    [(sig, sent_at)] = _rows(a, "SELECT sender_sig, sent_at FROM p2p_messages WHERE message_uuid = %s", (str(m5),))
    assert (bytes(sig), sent_at) == (b"\x01" * 64, T0 - timedelta(seconds=3))
    back = _merge(_backup(a, tmp_path / "a2"), b)
    assert back["merged"]["invites"] == 1                            # inv2
    assert _rows(b, "SELECT taken_at IS NOT NULL FROM sent_invites WHERE invite_id = %s", (str(inv1),)) == [(True,)]


def test_requests_merge_by_their_code_dismissed_on_either_side_and_one_a_contact_holds_is_answered(clones, tmp_path):
    """Requests waiting for Add back, by the adder's code: the later add's
    time; dismissed on either side is dismissed; the later answer holds; one
    under a code another key's request holds keeps this node's; one a
    contact on the merged side holds is answered; a second merge adds
    nothing."""
    a, b = clones["a"], clones["b"]
    k1, k2, k3, k4, k5, k6 = "c1" * 32, "c2" * 32, "c3" * 32, "c4" * 32, "c5" * 32, "c6" * 32
    insert = ("INSERT INTO friend_requests (invite_code, public_key_hex, username, requested_at, ignored_at,"
              " answered_at) VALUES (%s, %s, %s, %s, %s, %s)")
    hour = timedelta(hours=1)
    _exec(a, [(insert, ("rq1", k1, "rq1", T0, None, None)), (insert, ("rq2", k2, "rq2", T0, T0, None)),
              (insert, ("rq5", k5, "rq5", T0, None, None)), (insert, ("rq6", k6, "rq6", T0 + hour, None, None))])
    _exec(b, [(insert, ("rq1", k1, "rq1", T0 + hour, T0 + 2 * hour, None)),
              (insert, ("rq2", k2, "rq2", T0 - hour, None, None)),
              (insert, ("rq3", k3, "rq3", T0, None, None)), (insert, ("rq4", k4, "rq4", T0, None, None)),
              (insert, ("rq5", k3, "rq5", T0 + hour, T0 + hour, None)),
              (insert, ("rq6", k6, "rq6", T0, None, T0)), _friend(k4, "rq4")])
    got = _merge(_backup(b, tmp_path / "b3"), a)
    assert got["merged"]["requests"] == 2                              # rq3 and rq4 were not here
    query = ("SELECT invite_code, public_key_hex, requested_at, ignored_at IS NOT NULL, answered_at"
             " FROM friend_requests WHERE invite_code LIKE 'rq%'")
    rows = {r[0]: r[1:] for r in _rows(a, query)}
    assert rows == {"rq1": (k1, T0 + hour, True, None), "rq2": (k2, T0, True, None), "rq3": (k3, T0, False, None),
                    "rq4": (k4, T0, False, T0),                        # answered by the merged contact
                    "rq5": (k5, T0, False, None),                      # another key's: this node's kept
                    "rq6": (k6, T0 + hour, False, T0)}                 # a later add than the answer: waiting
    again = _merge(_backup(b, tmp_path / "b4"), a)
    assert again["merged"]["requests"] == 0
    assert {r[0]: r[1:] for r in _rows(a, query)} == rows


def _witness(subject, channel="probe", seen=T0, *, signed=False, via=None):
    return ("""INSERT INTO p2p_witness (subject, cert_payload, cert_sig, issuer, cert_v, issued_at, method,
                                       difficulty, params_version, channel, via, seen_at, author_pubkey,
                                       signature)
               VALUES (%s, 'sautium-birth:v4:' || %s, %s, %s, 4, %s, 'pow', 32, 1, %s, %s, %s, %s, %s)""",
            (subject, subject, "5a" * 64, "aa" * 32, T0 - timedelta(days=30), channel, via, seen,
             PUB if signed else None, "6b" * 64 if signed else None))


def _failed(pubkey):
    """A key whose proof failed here, its ban row evicted past the cap."""
    return ("""INSERT INTO p2p_identities (pubkey, cert_v, method, issued_at, difficulty, params_version,
                                          issuer, cert_sig, status)
               VALUES (%s, 4, 'pow', now(), 32, 1, %s, %s, 'failed')""", (pubkey, "aa" * 32, "5a" * 64))


def test_witness_records_merge_insert_only(clones, tmp_path):
    """Evidence is never replaced: a sighting this node lacks comes in under a
    fresh id (the dump's one may be a live row's), a sighting it holds keeps
    its row even when the backup's is earlier, and the guard that refuses any
    change or deletion is never met."""
    a, b = clones["a"], clones["b"]
    only_b, both, only_a, banned, unsigned = "71" * 32, "72" * 32, "73" * 32, "74" * 32, "75" * 32
    _exec(a, [_witness(only_a), _witness(both, seen=T0 + timedelta(days=2)),
              ("INSERT INTO p2p_node_bans (pubkey, reason) VALUES (%s, 'test')", (banned,))])
    _exec(b, [_witness(only_b, signed=True), _witness(both, seen=T0 + timedelta(days=1), signed=True),
              _witness(banned, signed=True), _witness(PUB, signed=True), _witness(unsigned)])
    ids_a = dict(_rows(a, "SELECT subject, id FROM p2p_witness"))
    ids_b = dict(_rows(b, "SELECT subject, id FROM p2p_witness"))
    assert ids_b[only_b] in ids_a.values()            # the dump's id names a live row here
    got = _merge(_backup(b, tmp_path / "b"), a)
    assert got["merged"]["witness"] == 2              # not a banned key's, not this node's own
    rows = {r[0]: r[1:] for r in _rows(a, "SELECT subject, id, seen_at, signature FROM p2p_witness")}
    assert set(rows) == {only_a, both, only_b, unsigned}       # unsigned: this very key's backup
    assert rows[only_b][0] not in ids_a.values() and rows[only_b][1:] == (T0, "6b" * 64)
    assert rows[both] == (ids_a[both], T0 + timedelta(days=2), None)      # this node's own record stays
    assert _merge(_backup(b, tmp_path / "b2"), a)["merged"]["witness"] == 0


def test_a_retired_keys_backup_brings_only_signed_witness_records(clones, tmp_path):
    """A row the other machine had not signed would be signed here by a key
    that did not see it: from a backup written under a retired key, only the
    signed ones come over."""
    a, b = clones["a"], clones["b"]
    signed, unsigned = "81" * 32, "82" * 32
    _exec(b, [_witness(signed, signed=True), _witness(unsigned)])
    got = life_merge.merge_backup(_backup(b, tmp_path / "b"), target=a, seeds=[OTHER_SEED, SEED],
                                  previous=[PUB])
    assert got["merged"]["witness"] == 1
    assert {r[0] for r in _rows(a, "SELECT subject FROM p2p_witness WHERE subject = ANY(%s)",
                                ([signed, unsigned],))} == {signed}


def test_a_backup_from_before_the_witness_record_still_merges(tmp_path):
    """Every .sbk written before migration 044 has no p2p_witness: a life
    table the backup predates merges as empty, the rest as ever."""
    try:
        admin = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the merge test: {e}")
    admin.autocommit = True
    from desktop import db_init
    old, new = "sautium_merge_test_043", "sautium_merge_test_044"
    try:
        for name in (old, new):
            nb._drop_database(admin, name)
            with admin.cursor() as cur:
                cur.execute(f"CREATE DATABASE {name}")
            conn = psycopg2.connect(dbname=name, **PG)
            db_init.apply_migrations(conn)
            conn.commit()
            conn.close()
        _exec(_target(old), [
            ("DROP TABLE p2p_witness; DROP TYPE p2p_witness_channel; "
             "DROP FUNCTION notify_witness_recorded(), p2p_witness_guard_update(), p2p_witness_guard_delete(); "
             "DELETE FROM _schema_migrations WHERE filename = '044_p2p_witness.sql'", None),
            _friend(F1, "inv1")])
        got = _merge(_backup(_target(old), tmp_path / "old"), _target(new))
        assert got["merged"]["witness"] == 0 and got["merged"]["friends"] == 1
        assert got["loaded"]["p2p_witness"] == 0
    finally:
        for name in (old, new):
            nb._drop_database(admin, name)
        admin.close()


def test_witness_records_merge_as_the_recorder_takes_them(clones, tmp_path):
    """Run last: witness rows can never be deleted, and the clones are the
    module's. No sighting of a key whose proof failed here, its ban row gone, and
    none a key refused here delivered — refused here, or on the backup's
    machine for a key this node's registry did not hold."""
    a, b = clones["a"], clones["b"]
    failed, banned_via, failed_via, honest_via = "91" * 32, "92" * 32, "93" * 32, "94" * 32
    carried_banned, carried_failed, carried_honest = "95" * 32, "96" * 32, "97" * 32
    _exec(a, [_failed(failed), ("INSERT INTO p2p_node_bans (pubkey, reason) VALUES (%s, 'test')",
                                (banned_via,))])
    _exec(b, [_failed(failed_via), _witness(failed, signed=True),
              _witness(carried_banned, "carried", signed=True, via=banned_via),
              _witness(carried_failed, "carried", signed=True, via=failed_via),
              _witness(carried_honest, "carried", signed=True, via=honest_via)])
    _merge(_backup(b, tmp_path / "b"), a)        # the module's earlier rows of b may come too
    assert _rows(a, "SELECT subject, via FROM p2p_witness WHERE subject = ANY(%s)",
                 ([failed, carried_banned, carried_failed, carried_honest],)) == [
        (carried_honest, honest_via)]


def test_comparisons_by_ear_merge_by_their_hqplayer_and_start_once(clones, tmp_path):
    """AB-1's record is life data: a sitting and its duels come over under
    this node's row of the same HQPlayer — the one that reports the same name
    and product about itself, whatever the person labelled it — keyed by
    when the sitting began, so a second merge adds nothing. A sitting still
    going, or one on an HQPlayer this node has no row of, does not come; a
    merged one owes this HQPlayer no put-back."""
    a, b = clones["a"], clones["b"]
    sitting = ("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form, from_s,
                                               length_s, tolerance_s, champion, picked, started_at, ended_at,
                                               ended, owed)
                  VALUES ((SELECT id FROM hqp_endpoints WHERE name = %s), '6.3.3', 'pcm', '1x', FALSE, 'chain',
                          10, 10, 0.15, 'xla', 'xla', %s, %s, %s, %s) RETURNING id""")
    _exec(a, [("INSERT INTO hqp_endpoints (name, product, hqp_name) VALUES ('Desk', 'HQPlayer Desktop', 'STUDIO')",
               None)])
    _exec(b, [("INSERT INTO hqp_endpoints (name, product, hqp_name) VALUES ('Studio PC', 'HQPlayer Desktop', 'STUDIO')",
               None),
              ("INSERT INTO hqp_endpoints (name, product, hqp_name) VALUES ('Elsewhere', 'HQPlayer Embedded', 'BOX')",
               None),
              (sitting, ("Studio PC", T0, T0 + timedelta(minutes=3), "done", True)),
              (sitting, ("Studio PC", T0 + timedelta(hours=1), None, None, False)),        # still going
              (sitting, ("Elsewhere", T0 + timedelta(hours=2), T0 + timedelta(hours=2), "done", False)),
              ("""INSERT INTO hqp_ab_duels (sitting_id, n, first_name, second_name, answer, axis, silence_s,
                                            second_first)
                  SELECT id, n, 'xla', 'ext2', 'same', 'phase', 2.5, n = 2
                    FROM hqp_ab_sittings, generate_series(1, 2) n
                   WHERE started_at = %s""", (T0,)),
              ("""INSERT INTO hqp_ab_slips (sitting_id, n, filter, cause, warm)
                  SELECT id, 1, 'ext2', 'check', FALSE FROM hqp_ab_sittings WHERE started_at = %s""", (T0,))])
    got = _merge(_backup(b, tmp_path / "b"), a)
    assert got["merged"]["comparisons"] == 1 and got["merged"]["duels"] == 2 and got["merged"]["slips"] == 1
    # AB-2: each duel's silence and each slip's cause come with it
    assert _rows(a, "SELECT DISTINCT silence_s::float FROM hqp_ab_duels") == [(2.5,)]
    # AB-5: and the order a blind step was heard in
    assert _rows(a, "SELECT n, second_first FROM hqp_ab_duels ORDER BY n") == [(1, False), (2, True)]
    assert _rows(a, "SELECT filter, cause::text, warm FROM hqp_ab_slips") == [("ext2", "check", False)]
    assert got["waiting"]["comparisons"] == 1
    assert _rows(a, """SELECT e.name, s.ended::text, s.owed, s.picked, count(d.n)
                         FROM hqp_ab_sittings s JOIN hqp_endpoints e ON e.id = s.hqp_endpoint_id
                         LEFT JOIN hqp_ab_duels d ON d.sitting_id = s.id
                        GROUP BY 1, 2, 3, 4""") == [("Desk", "done", False, "xla", 2)]
    again = _merge(_backup(b, tmp_path / "b2"), a)
    assert again["merged"]["comparisons"] == 0 and again["merged"]["duels"] == 0 and again["merged"]["slips"] == 0


def test_withheld_records_merge_by_track_and_the_terms_acceptance_stays_behind(clones, tmp_path):
    """The owner's word to a rightholder holds on the machine he moved to
    (TERMS-1, his answer of 2026-12-14): what he withheld from serving comes
    over by track and kind — a row here keeps its own note and time — and
    one naming a track this node does not know waits for it. His acceptance
    of the network's terms does not come: a node set up anew asks again."""
    a, b = clones["a"], clones["b"]
    both, here_too, unknown = (str(uuid.UUID(int=n)) for n in (0x7E1, 0x7E2, 0x7E3))
    track = "INSERT INTO tracks (id, title) VALUES (%s, %s) ON CONFLICT DO NOTHING"
    withhold = "INSERT INTO withheld_records (track_id, kind, note, withheld_at) VALUES (%s, %s, %s, %s)"
    _exec(a, [(track, (both, "w1")), (track, (here_too, "w2")),
              (withhold, (here_too, "segments", "the letter here", T0 + timedelta(days=2)))])
    _exec(b, [(track, (both, "w1")), (track, (here_too, "w2")), (track, (unknown, "w3")),
              (withhold, (both, "lyrics_vector", "the letter of 12-01", T0)),
              (withhold, (both, "segments", None, T0)),
              (withhold, (here_too, "segments", "the letter there", T0)),
              (withhold, (unknown, "instruments", None, T0)),
              ("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)", ("ab" * 32,))])
    got = _merge(_backup(b, tmp_path / "b"), a)
    assert got["merged"]["withheld"] == 2 and got["waiting"]["withheld"] == 1
    withheld = "SELECT track_id::text, kind::text, note, withheld_at FROM withheld_records ORDER BY 1, 2"
    assert _rows(a, withheld) == [(both, "lyrics_vector", "the letter of 12-01", T0),
                                  (both, "segments", None, T0),
                                  (here_too, "segments", "the letter here", T0 + timedelta(days=2))]
    assert _rows(a, "SELECT count(*) FROM terms_accepted") == [(0,)]
    again = _merge(_backup(b, tmp_path / "b2"), a)
    assert again["merged"]["withheld"] == 0 and again["waiting"]["withheld"] == 1
    # the track arrives (sync, a share import): the next merge lands its row
    _exec(a, [(track, (unknown, "w3"))])
    assert _merge(_backup(b, tmp_path / "b3"), a)["merged"]["withheld"] == 1
    assert _rows(a, "SELECT kind::text FROM withheld_records WHERE track_id = %s", (unknown,)) == [("instruments",)]


def test_an_evening_finds_its_album_under_the_id_it_has_here(clones, tmp_path):
    """An album's id is its title and its artist's name, and the canon gives a
    card its artist's in place of the tag's credit (CANON-WHOLE-1): a backup of
    before names the evening's album by an id this node no longer has. Its
    songs' files say which album it is; one with no file here names none."""
    a, b = clones["a"], clones["b"]
    was, now, gone = (str(uuid.UUID(int=0xA1B0 + n)) for n in range(3))
    sid, other = str(uuid.UUID(int=0x5E6)), str(uuid.UUID(int=0x5E7))
    for target, album in ((a, now), (b, was)):
        _exec(target, [("INSERT INTO tracks (id, title) VALUES (%s, 'one'), (%s, 'two'), (%s, 'three') "
                        "ON CONFLICT DO NOTHING", (str(T1), str(T2), str(T3))),
                       ("INSERT INTO albums (id, title) VALUES (%s, 'Tidewater')", (album,)),
                       ("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m/tidewater')", (album,)),
                       ("INSERT INTO media_files (track_id, album_variant_id, file_path) SELECT t, v.id, '/m/tidewater/' || t "
                        "FROM album_variants v, unnest(%s::uuid[]) t", ([str(T1), str(T2)],))])
    _exec(b, [("INSERT INTO albums (id, title) VALUES (%s, 'Streamed')", (gone,))]
          + _session(sid, ended=True, tracks=[T1, T2]) + _session(other, ended=True, tracks=[T3])
          + [("UPDATE listening_sessions SET origin_album_id = %s WHERE id = %s", (album, s)) for album, s in ((was, sid), (gone, other))]
          + [("UPDATE session_tracks SET album_id = %s WHERE session_id = %s", (album, s)) for album, s in ((was, sid), (gone, other))])
    _merge(_backup(b, tmp_path / "b"), a)
    asked = {"s": [sid, other]}
    assert _rows(a, "SELECT origin_album_id::text FROM listening_sessions WHERE id = ANY(%(s)s::uuid[]) ORDER BY id",
                 asked) == [(now,), (None,)]
    assert _rows(a, "SELECT album_id::text FROM session_tracks WHERE session_id = ANY(%(s)s::uuid[]) "
                    "ORDER BY session_id, position", asked) == [(now,), (now,), (None,)]
    # gone on with there since: what comes to it here is of the album here
    _exec(b, [("INSERT INTO session_tracks (session_id, position, track_id, album_id) VALUES (%s, 2, %s, %s)", (sid, str(T1), was))])
    assert _merge(_backup(b, tmp_path / "again"), a)["merged"]["sessions_grown"] == 1
    assert _rows(a, "SELECT album_id::text FROM session_tracks WHERE session_id = %s ORDER BY position", (sid,)) == [(now,)] * 3


def test_a_session_gone_on_with_on_both_machines_merges_to_the_union_in_either_order(clones, tmp_path):
    """B-503: a Play from Listening history went on with the same session on
    each machine. The merge makes it the union on either: every span it was
    the live queue, its first start and its last end, this node's slots as
    they are and the other's besides (a track it holds twice is two slots),
    and the stop of the later listen; a second merge changes nothing, and a
    session this node holds whole is left as it is."""
    a, b = clones["a"], clones["b"]
    sid = str(uuid.UUID(int=0x5E5))
    h = lambda n: T0 + timedelta(hours=n)

    def gone_on(target, slots, stop, spans):
        _exec(target, [
            ("INSERT INTO listening_sessions (id, origin, title, track_count, started_at, ended_at, live_spans) "
             "VALUES (%s, 'mix', 'Mix', %s, %s, %s, tstzmultirange(VARIADIC %s::tstzrange[]))",
             (sid, len(slots), h(spans[0][0]), h(spans[-1][1]),
              [f"[{h(x).isoformat()},{h(y).isoformat()}]" for x, y in spans]))]
            + [("INSERT INTO session_tracks (session_id, position, track_id, stop_seconds) VALUES (%s, %s, %s, %s)",
                (sid, pos, str(t), stop[1] if stop and stop[0] == pos else None)) for pos, t in enumerate(slots)])

    gone_on(a, [T1, T2, T3], (1, 50.0), [(5, 6), (8, 9)])
    gone_on(b, [T1, T2, T1], (2, 20.0), [(5, 6), (10, 11)])
    file_a, file_b = _backup(a, tmp_path / "a"), _backup(b, tmp_path / "b")

    def held(target):
        return (_rows(target, "SELECT started_at, ended_at, live_spans::text, track_count, title "
                              "FROM listening_sessions WHERE id = %s", (sid,))[0],
                _rows(target, "SELECT track_id::text, stop_seconds::float FROM session_tracks "
                              "WHERE session_id = %s ORDER BY position", (sid,)))

    assert _merge(file_b, a)["merged"]["sessions_grown"] == 1
    assert _merge(file_a, b)["merged"]["sessions_grown"] == 1
    (row_a, slots_a), (row_b, slots_b) = held(a), held(b)
    assert row_a == row_b and row_a[:2] == (h(5), h(11)) and row_a[3:] == (4, "Mix")
    assert _rows(a, "SELECT array_agg(upper(r) ORDER BY r) FROM listening_sessions, unnest(live_spans) r "
                    "WHERE id = %s", (sid,))[0][0] == [h(6), h(9), h(11)]
    # each keeps its own order and the other's slot after it; the stop is the
    # later listen's — b's, on its second T1 — on both
    assert slots_a == [(str(T1), None), (str(T2), None), (str(T3), None), (str(T1), 20.0)]
    assert slots_b == [(str(T1), None), (str(T2), None), (str(T1), 20.0), (str(T3), None)]

    for file, target in ((file_b, a), (file_a, b), (_backup(b, tmp_path / "b2"), a)):
        again = _merge(file, target)
        assert again["merged"]["sessions_grown"] == 0 and again["merged"]["sessions"] == 0
    assert (held(a), held(b)) == ((row_a, slots_a), (row_b, slots_b))

    # One that is the live queue here waits for a merge after its archive:
    # the merge's transaction never holds the row the one writer archives next
    _exec(a, [("UPDATE listening_sessions SET ended_at = NULL, "
               "live_spans = live_spans + tstzmultirange(tstzrange(%s, NULL)) WHERE id = %s", (h(14), sid))])
    _exec(b, [("UPDATE listening_sessions SET ended_at = %s, "
               "live_spans = live_spans + tstzmultirange(tstzrange(%s, %s, '[]')) WHERE id = %s",
               (h(13), h(12), h(13), sid))])
    file_b3 = _backup(b, tmp_path / "b3")
    assert _merge(file_b3, a)["merged"]["sessions_grown"] == 0
    assert _rows(a, "SELECT ended_at FROM listening_sessions WHERE id = %s", (sid,)) == [(None,)]
    _exec(a, [("UPDATE listening_sessions SET ended_at = %s, "
               "live_spans = live_spans * tstzmultirange(tstzrange(NULL, %s, '[]')) WHERE id = %s",
               (h(15), h(15), sid))])
    assert _merge(file_b3, a)["merged"]["sessions_grown"] == 1
    assert _rows(a, "SELECT ended_at, (SELECT count(*) FROM unnest(live_spans)) FROM listening_sessions "
                    "WHERE id = %s", (sid,)) == [(h(15), 5)]
