"""BACKGROUND-COST-1: the background passes do not ask again what they could
not answer, and read MusicBrainz's recordings by MBID.

- the credit-head canon keeps what it abstained with (artists.credit_head_asked)
  and asks a head again only when an input changes — each input a test, so a
  head never asked again fails one (B-180);
- `uq_mb_recording_gid` is the schema's, and the dump loader keeps it (B-179);
- the background canonize leaves an album still arriving to its files, an
  explicit scan or the start (E7);
- `promote_name_anchors` promotes from the artists' own files (E8; its
  phantom tier: test_phantom_anchor_db);
- the Latin backfills read a row with no Latin form once (E1–E3).

On the module's scratch database; MusicBrainz is tests/mb_fakes.py's fake."""

import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice, credit, drain, mbid  # noqa: E402


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node with the MusicBrainz dump (its marker set), the catalogue empty."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    fake = FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE listening_history, similar_artists, artist_name_aliases CASCADE")
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"d1\"')")
    yield conn, fake
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def slice_node(scratch_dsn, monkeypatch):
    """A node with slices and no dump: its decisions read MusicBrainz's answers."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    fake = FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE listening_history, similar_artists CASCADE")
    yield conn, fake
    conn.close()
    pool.closeall()
    engine.dispose()


def _head(cur, name: str, *recordings: str) -> str:
    """A credit head: phantom slots credited to it, listened to, no files."""
    head = str(uuid.uuid4())
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (head, name))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Comp')", (album,))
    for n, rec in enumerate(recordings, start=1):
        _slot(cur, head, album, n, rec)
    return head


def _slot(cur, head: str, album: str, position: int, recording: str) -> None:
    track = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"Tune {position}"))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, head))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid, length_ms) "
                "VALUES (%s, %s, %s, %s, 200000)", (album, track, position, recording))
    cur.execute("INSERT INTO listening_history (track_id, started_at, ended_at, duration_listened, "
                "completed, skipped) VALUES (%s, %s, %s, 200, TRUE, FALSE)",
                (track, datetime(2026, 9, 1, tzinfo=timezone.utc),
                 datetime(2026, 9, 1, 0, 4, tzinfo=timezone.utc)))


def _namesakes(cur, name: str, *recordings: str) -> None:
    """Two MusicBrainz artists of `name`, both credited on each recording."""
    s = Slice(cur)
    c = s.credit((s.artist(mbid(), name), name), (s.artist(mbid(), name), name))
    g = s.release_group(mbid(), "Comp", c)
    s.release(mbid(), "Comp", g, c, [(f"Tune {i}", 200000, r) for i, r in enumerate(recordings, 1)])


def _asked(cur, head: str):
    cur.execute("SELECT credit_head_asked FROM artists WHERE id = %s", (head,))
    return cur.fetchone()[0]


# ------------------------------------------------------------------ B-180

def test_an_ambiguous_head_is_not_asked_again_on_the_same_inputs(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, _fake = node
    rec = mbid()
    with conn.cursor() as cur:
        _namesakes(cur, "Luna", rec)
        head = _head(cur, "Luna", rec)

    first = canonize_engaged_credit_heads()
    assert first["candidates"] == 1 and first["ambiguous"] == 1
    with conn.cursor() as cur:
        assert _asked(cur, head) is not None
    assert canonize_engaged_credit_heads()["candidates"] == 0


def test_a_head_is_asked_again_when_a_slot_of_it_gains_a_recording(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, _fake = node
    rec, more = mbid(), mbid()
    with conn.cursor() as cur:
        _namesakes(cur, "Luna", rec, more)
        head = _head(cur, "Luna", rec)
    canonize_engaged_credit_heads()
    with conn.cursor() as cur:
        cur.execute("SELECT album_id FROM album_tracks at2 JOIN track_artists ta ON ta.track_id = at2.track_id "
                    "WHERE ta.artist_id = %s", (head,))
        _slot(cur, head, str(cur.fetchone()[0]), 2, more)
    assert canonize_engaged_credit_heads()["candidates"] == 1


def test_a_head_is_asked_again_when_musicbrainz_data_here_changes(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, _fake = node
    rec = mbid()
    with conn.cursor() as cur:
        _namesakes(cur, "Luna", rec)
        _head(cur, "Luna", rec)
    canonize_engaged_credit_heads()
    with conn.cursor() as cur:
        cur.execute("UPDATE user_settings SET value = '\"d2\"' WHERE key = 'musicbrainz.db_version'")
    assert canonize_engaged_credit_heads()["candidates"] == 1


def test_a_head_is_asked_again_when_its_name_changes(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, _fake = node
    rec = mbid()
    with conn.cursor() as cur:
        _namesakes(cur, "Luna", rec)
        head = _head(cur, "Luna", rec)
    canonize_engaged_credit_heads()
    with conn.cursor() as cur:
        cur.execute("UPDATE artists SET name = ' luna ' WHERE id = %s", (head,))
    assert canonize_engaged_credit_heads()["candidates"] == 0     # compared as the rule compares it
    with conn.cursor() as cur:
        cur.execute("UPDATE artists SET name = 'Luna Sea' WHERE id = %s", (head,))
    assert canonize_engaged_credit_heads()["candidates"] == 1


def test_a_head_is_asked_again_when_the_rule_moves(node, monkeypatch):
    from canon import phantom
    conn, _fake = node
    rec = mbid()
    with conn.cursor() as cur:
        _namesakes(cur, "Luna", rec)
        _head(cur, "Luna", rec)
    phantom.canonize_engaged_credit_heads()
    monkeypatch.setattr(phantom, "CREDIT_HEAD_RULE", phantom.CREDIT_HEAD_RULE + 1)
    assert phantom.canonize_engaged_credit_heads()["candidates"] == 1


def test_a_head_anchored_leaves_the_set(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, _fake = node
    rec = mbid()
    with conn.cursor() as cur:
        s = Slice(cur)
        gid = mbid()
        c = s.credit((s.artist(gid, "Mike"), "Mike"))
        s.release(mbid(), "Comp", s.release_group(mbid(), "Comp", c), c, [("Tune 1", 200000, rec)])
        head = _head(cur, "Mike", rec)
    assert canonize_engaged_credit_heads()["canonized"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT mbid::text FROM artist_mbids WHERE artist_id = %s", (head,))
        assert cur.fetchall() == [(gid,)]
    assert canonize_engaged_credit_heads()["candidates"] == 0


def test_without_the_dump_a_waiting_head_keeps_nothing_and_a_new_answer_asks_it_again(slice_node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, fake = slice_node
    rec = mbid()
    fake.recording(rec, "Tune 1", 200000, credit(("Somebody", mbid())))
    with conn.cursor() as cur:
        head = _head(cur, "Mike", rec)

    assert canonize_engaged_credit_heads().get("waiting") == 1
    with conn.cursor() as cur:
        assert _asked(cur, head) is None
    drain()
    assert canonize_engaged_credit_heads()["unresolved"] == 1
    assert canonize_engaged_credit_heads()["candidates"] == 0
    with conn.cursor() as cur:
        cur.execute("UPDATE mbws_answers SET answered_at = answered_at + interval '1 second' "
                    "WHERE kind = 'recording' AND mbid = %s", (rec,))
    assert canonize_engaged_credit_heads()["candidates"] == 1


# ------------------------------------------------------------------ B-179

def test_a_recording_is_one_row_by_its_mbid_and_the_loader_keeps_the_index(node, tmp_path):
    import psycopg2
    import dump_common
    conn, _fake = node
    with conn.cursor() as cur:
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_mb_recording_gid'")
        assert cur.fetchone()[0].endswith("USING btree (gid)")
        cur.execute("INSERT INTO mb_recording (id, gid, name) VALUES (1, %s, 'a')", (rec := mbid(),))
        with pytest.raises(psycopg2.errors.UniqueViolation):
            cur.execute("INSERT INTO mb_recording (id, gid, name) VALUES (2, %s, 'b')", (rec,))
    ddl = dump_common.collect_index_ddl(conn, ["mb_recording"], str(tmp_path / "ddl.json"))
    assert "uq_mb_recording_gid" in ddl["mb_recording"]


# ------------------------------------------------------------------ E7

def test_the_background_canonize_leaves_an_album_still_arriving_and_an_explicit_scan_takes_it(node):
    from canon import distill_uncanonized
    from canon.content import canonicalize_pending
    conn, _fake = node
    with conn.cursor() as cur:
        lib = Library(cur, "Aurora")
        album = lib.album("LP", [("T1", 200.0), ("T2", 210.0)])
        cur.execute("UPDATE media_files SET track_total = 12 WHERE album_variant_id IN "
                    "(SELECT id FROM album_variants WHERE album_id = %s)", (album,))
        cur.execute("UPDATE artists SET last_mb_sync = now() + interval '1 minute' WHERE id = %s", (lib.id,))

    assert distill_uncanonized(limit=50)["content"]["pending"] == 0
    assert canonicalize_pending(take_arriving=True)["pending"] == 1


# ------------------------------------------------------------------ E8

def test_a_name_exact_artist_is_promoted_from_its_own_files(node):
    from canon.content import promote_name_anchors
    conn, _fake = node
    gid, rec, other = mbid(), mbid(), mbid()
    with conn.cursor() as cur:
        s = Slice(cur)
        c = s.credit((s.artist(gid, "Aurora"), "Aurora"))
        s.release(mbid(), "LP", s.release_group(mbid(), "LP", c), c, [("T1", 200000, rec)])
        lib = Library(cur, "Aurora")
        album = lib.album("LP", [("T1", 200.0)])
        cur.execute("UPDATE media_files SET recording_mbid = %s WHERE album_variant_id IN "
                    "(SELECT id FROM album_variants WHERE album_id = %s)", (rec, album))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                    (gid, lib.id))
        stranger = Library(cur, "Nobody")
        stranger.album("EP", [("N1", 100.0)])
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                    (other, stranger.id))

    assert promote_name_anchors() == {"promoted": 1}
    with conn.cursor() as cur:
        cur.execute("SELECT artist_id::text, confidence::text FROM artist_mbids ORDER BY 2")
        assert cur.fetchall() == [(stranger.id, "name_exact"), (lib.id, "overlap_verified")]
    assert promote_name_anchors() == {"promoted": 0}


# ------------------------------------------------------------------ E1–E3

def test_a_phantom_row_with_no_latin_form_is_read_once(node):
    from backfill_name_latin import backfill_phantom
    conn, _fake = node
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, '???'), (%s, 'Okean')",
                    (str(uuid.uuid4()), str(uuid.uuid4())))
        cur.execute("UPDATE tracks SET title_latin = NULL")

    assert backfill_phantom("tracks") == 2
    assert backfill_phantom("tracks") == 0
    with conn.cursor() as cur:
        cur.execute("SELECT title, title_latin FROM tracks ORDER BY title")
        assert cur.fetchall() == [("???", None), ("Okean", "okean")]


def test_a_han_artist_with_no_alternate_reading_is_read_once(node, monkeypatch):
    import transliterate
    from backfill_name_latin import backfill_aliases
    conn, _fake = node
    read = []
    monkeypatch.setattr(transliterate, "latin_alt_forms", lambda s: read.append(s) or [])
    with conn.cursor() as cur:
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, '王菲')", (str(uuid.uuid4()),))

    backfill_aliases()
    backfill_aliases()
    assert read == ["王菲"]


def test_a_file_tag_reading_held_is_not_read_again(node):
    from backfill_name_latin import backfill_filetag_aliases
    conn, _fake = node
    with conn.cursor() as cur:
        lib = Library(cur, "三宅純")
        lib.album("Stolen From Strangers", [("Ring", 200.0)])
        cur.execute("UPDATE media_files SET raw_artist = 'Jun Miyake'")
        cur.execute("UPDATE artists SET name_latin = 'san zhai chun' WHERE id = %s", (lib.id,))

    assert backfill_filetag_aliases() == 1
    assert backfill_filetag_aliases() == 0
    with conn.cursor() as cur:
        cur.execute("SELECT alias_latin FROM artist_name_aliases WHERE artist_id = %s", (lib.id,))
        assert cur.fetchall() == [("jun miyake",)]


# ------------------------------------------------------- round 1's cases

def test_an_mbid_let_go_of_asks_the_kept_heads_again(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, _fake = node
    rec = mbid()
    with conn.cursor() as cur:
        _namesakes(cur, "Luna", rec)
        _head(cur, "Luna", rec)
        other = Library(cur, "Someone Else")
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'user')",
                    (held := mbid(), other.id))
    canonize_engaged_credit_heads()
    with conn.cursor() as cur:
        cur.execute("UPDATE artist_mbids SET confidence = 'name_exact' WHERE mbid = %s", (held,))
    assert canonize_engaged_credit_heads()["candidates"] == 0     # no MBID moved
    with conn.cursor() as cur:
        cur.execute("DELETE FROM artist_mbids WHERE mbid = %s", (held,))
    assert canonize_engaged_credit_heads()["candidates"] == 1
    assert canonize_engaged_credit_heads()["candidates"] == 0


def test_without_the_dump_an_answer_growing_stale_asks_its_head_again(slice_node, monkeypatch):
    from datetime import timedelta
    import mb_answers
    from canon.phantom import canonize_engaged_credit_heads
    conn, fake = slice_node
    rec = mbid()
    fake.recording(rec, "Tune 1", 200000, credit(("Somebody", mbid())))
    with conn.cursor() as cur:
        _head(cur, "Mike", rec)
    canonize_engaged_credit_heads()
    drain()
    canonize_engaged_credit_heads()
    assert canonize_engaged_credit_heads()["candidates"] == 0
    monkeypatch.setattr(mb_answers, "FRESH", timedelta(0))
    assert canonize_engaged_credit_heads()["candidates"] == 1


def test_a_track_written_by_a_transaction_open_across_the_read_is_in_the_next_ask(node, scratch_dsn):
    import psycopg2
    from desktop.p2p import sync_queries
    conn, _fake = node
    with conn.cursor() as cur:
        lib = Library(cur, "Aurora")
        lib.album("LP", [("T1", 200.0)])
    writer = psycopg2.connect(scratch_dsn)
    try:
        with writer.cursor() as wcur:
            wcur.execute("SELECT now()")
            began = wcur.fetchone()[0]
            late = str(uuid.uuid4())
            wcur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Late')", (late,))
            wcur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                         (late, lib.id))
            at = sync_queries.gaps_at(conn)
            assert at == began
        writer.commit()
    finally:
        writer.close()
    tracks = {r["track"]: r["core"] for r in sync_queries.get_incomplete_since(conn, at, True)}
    assert tracks.get(late) is True


def test_the_changed_since_split_is_core_and_bulk_s(node, scratch_dsn):
    from desktop.p2p import sync_queries, sync_walk
    conn, _fake = node
    with conn.cursor() as cur:
        cur.execute("SELECT now() - interval '1 second'")
        since = cur.fetchone()[0]
        lib = Library(cur, "Aurora")
        lib.album("LP", [("Owned", 200.0)])
        phantom_of_owned, stranger, phantom = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Nobody')", (stranger,))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'P1'), (%s, 'P2')", (phantom_of_owned, phantom))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES "
                    "(%s, %s, 'primary'), (%s, %s, 'primary')", (phantom_of_owned, lib.id, phantom, stranger))
        cur.execute("SELECT t.id::text FROM tracks t JOIN media_files mf ON mf.track_id = t.id")
        owned = cur.fetchone()[0]
    on = {r["track"]: r["core"] for r in sync_queries.get_incomplete_since(conn, since, True)}
    assert on == {owned: True, phantom_of_owned: True, phantom: False}
    gaps = sync_walk.open_gaps(scratch_dsn)
    try:
        full = {t: c for batch in gaps.batches() for t, c in batch}
    finally:
        gaps.close()
    assert full == on
    off = {r["track"]: r["core"] for r in sync_queries.get_incomplete_since(conn, since, False)}
    assert off[owned] is True and off[phantom_of_owned] is False


def test_a_track_the_canon_re_keys_is_written_since(node):
    from desktop.p2p import sync_queries
    conn, _fake = node
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title, updated_at) VALUES (%s, 'X', now() - interval '1 day')",
                    (old,))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) "
                    "VALUES (%s, %s, 'primary')", (old, Library(cur, "Aurora").id))
        cur.execute("SELECT now() - interval '1 second'")
        since = cur.fetchone()[0]
        assert sync_queries.get_incomplete_since(conn, since, True) == []
        cur.execute("UPDATE tracks SET id = %s WHERE id = %s", (new, old))
    assert [r["track"] for r in sync_queries.get_incomplete_since(conn, since, True)] == [new]


def test_the_delta_keeps_one_row_of_a_recording_a_slice_held_twice(node):
    conn, _fake = node
    delta = next((BACKEND.parent / "desktop" / "migrations").glob("*_background_cost.sql")).read_text()
    gid = mbid()
    with conn.cursor() as cur:
        cur.execute("DROP INDEX uq_mb_recording_gid")
        cur.execute("INSERT INTO mb_recording (id, gid, name) VALUES (7, %s, 'kept'), (9, %s, 'dropped')",
                    (gid, gid))
        cur.execute(delta)
        cur.execute(delta)                                # idempotent
        cur.execute("SELECT id, name FROM mb_recording WHERE gid = %s", (gid,))
        assert cur.fetchall() == [(7, "kept")]
        cur.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'uq_mb_recording_gid'")
        assert cur.fetchone() == (1,)


def test_a_tag_that_reads_as_the_name_already_is_not_read(node):
    from backfill_name_latin import backfill_filetag_aliases
    conn, _fake = node
    with conn.cursor() as cur:
        lib = Library(cur, "Björk")
        lib.album("Debut", [("Human Behaviour", 200.0)])
        cur.execute("UPDATE media_files SET raw_artist = 'Bjork'")
        cur.execute("UPDATE artists SET name_latin = 'bjork' WHERE id = %s", (lib.id,))
    calls = []
    import transliterate
    real = transliterate.latinize
    try:
        transliterate.latinize = lambda s: calls.append(s) or real(s)
        assert backfill_filetag_aliases() == 0
    finally:
        transliterate.latinize = real
    assert calls == []


def test_the_japanese_reader_is_not_built_for_artists_all_read(node, monkeypatch):
    import transliterate
    from backfill_name_latin import backfill_aliases
    conn, _fake = node

    def built():
        raise AssertionError("the reader was built")

    monkeypatch.setattr(transliterate, "alt_forms_rev", built)
    assert backfill_aliases() == 0


def test_a_process_without_the_japanese_reader_reads_the_never_read_rows_past_its_rule_0_ones(
        node, monkeypatch):
    """The background step reads a batch (`limit`): rows read under the
    degraded rule (0) must neither take it nor be read again by a process
    that already failed to build the reader."""
    import transliterate
    from backfill_name_latin import backfill_aliases
    conn, _fake = node
    read = []
    monkeypatch.setattr(transliterate, "_cutlet_unavailable", True)
    monkeypatch.setattr(transliterate, "latin_alt_forms", lambda s: read.append(s) or [])
    fresh = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO artists (id, name, alias_read_rev) VALUES (%s, '王菲', 0)", (str(uuid.uuid4()),))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, '邓丽君')", (fresh,))
    backfill_aliases(limit=1)
    backfill_aliases(limit=1)
    assert read == ["邓丽君"]
    with conn.cursor() as cur:
        cur.execute("SELECT alias_read_rev FROM artists WHERE id = %s", (fresh,))
        assert cur.fetchone() == (0,)


# ------------------------------------------------------- what lets an MBID go

def _epoch(cur):
    cur.execute("SELECT last_value, is_called FROM mbid_releases")
    return cur.fetchone()


def test_the_release_epoch_moves_when_no_row_holds_an_mbid_any_more_and_only_then(node):
    conn, _fake = node
    with conn.cursor() as cur:
        a, b = Library(cur, "A One"), Library(cur, "B Two")
        m1, m2 = mbid(), mbid()
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'user')", (m1, a.id))

        def moved(sql, params):
            before = _epoch(cur)
            cur.execute(sql, params)
            return _epoch(cur) != before

        assert not moved("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'user') "
                         "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id", (m1, a.id))
        assert not moved("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'user') "
                         "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id", (m1, b.id))
        assert not moved("UPDATE artist_mbids SET artist_id = %s WHERE mbid = %s", (a.id, m1))
        assert not moved("UPDATE artist_mbids SET confidence = 'name_exact' WHERE mbid = %s", (m1,))
        assert moved("UPDATE artist_mbids SET mbid = %s WHERE mbid = %s", (m2, m1))
        assert not moved("DELETE FROM artists WHERE id = %s", (b.id,))          # it held nothing
        assert moved("DELETE FROM artists WHERE id = %s", (a.id,))              # its binding cascades


# ------------------------------------------------------------------ R4

@pytest.mark.parametrize("batch, notified", [
    ({"similar": {"stored": 3}}, ["NOTIFY sautium_enrich_done"]),
    ({"discography": {"new_albums": 2}}, ["NOTIFY sautium_sync_request"]),
])
def test_the_pass_asks_for_a_sync_only_for_tracks_it_minted(monkeypatch, batch, notified):
    """A similar-artist stub has no track: no peer could answer for it."""
    import background_enrichment as be
    import db_pool
    import notary
    from routers import host, settings as settings_router, support
    sent = []
    monkeypatch.setattr(be, "_state", {**be._state, "running": True, "cancel": False, "waiting": None})
    monkeypatch.setattr(host, "check_if_due", lambda: None)
    monkeypatch.setattr(support, "sweep_if_due", lambda: None)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(notary, "wake", lambda *a, **k: None)
    monkeypatch.setattr(db_pool, "db_execute", lambda sql, *a: sent.append(sql))
    monkeypatch.setattr(be, "_run_network_steps", lambda: ({k: v for k, v in batch.items() if k == "similar"}, False))
    monkeypatch.setattr(be, "_run_local_model_steps", lambda: ({}, False))
    monkeypatch.setattr(be, "_run_db_steps", lambda: {k: v for k, v in batch.items() if k == "discography"})
    monkeypatch.setattr(be, "_sleep_until", lambda s: be._state.__setitem__("cancel", True))
    be._loop()
    assert sent == notified
