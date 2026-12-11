"""CANON-READS-1 (QUERY-AUDIT-1 § 3.3–3.4): the canon's two reads that cost the
master's database most of an hour's canon time.

- the credit heads read from the engaged set decides what it decided before:
  the same candidates, the same anchors, abstentions and digests, on heads of
  every kind its gates name (state identity, on both kinds of node);
- a phantom's name probe on `mb_artist` is an index scan, and the dump loader
  keeps that index; delta 106 is a no-op on the schema 001 made.

On the module's scratch database; MusicBrainz is tests/mb_fakes.py's fake."""

import hashlib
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

MIGRATIONS = Path(__file__).resolve().parent.parent / "desktop" / "migrations"


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node with the MusicBrainz dump (its marker set), the catalogue empty."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE listening_history, similar_artists, artist_name_aliases, "
                    "hqp_endpoints CASCADE")
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"d1\"')")
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def slice_node(scratch_dsn, monkeypatch):
    """A node with slices and no dump: its decisions read MusicBrainz's answers."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    fake = FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE listening_history, similar_artists, hqp_endpoints CASCADE")
    yield conn, fake
    conn.close()
    pool.closeall()
    engine.dispose()


def _artist(cur, name: str) -> str:
    aid = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
    return aid


def _album(cur) -> str:
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Comp')", (album,))
    return album


def _slot(cur, artist: str, album: str, position: int, recording, *, role="primary",
          listen=(True, False)) -> str:
    """A phantom slot credited to `artist`; `listen` (completed, skipped) or None."""
    track = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"Tune {position}"))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, %s)",
                (track, artist, role))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid, length_ms) "
                "VALUES (%s, %s, %s, %s, 200000)", (album, track, position, recording))
    if listen:
        cur.execute("INSERT INTO listening_history (track_id, started_at, ended_at, duration_listened, "
                    "completed, skipped) VALUES (%s, %s, %s, 200, %s, %s)",
                    (track, datetime(2026, 9, 1, tzinfo=timezone.utc),
                     datetime(2026, 9, 1, 0, 4, tzinfo=timezone.utc), *listen))
    return track


def _head(cur, name: str, *recordings, **kw) -> str:
    head = _artist(cur, name)
    album = _album(cur)
    for n, rec in enumerate(recordings, start=1):
        _slot(cur, head, album, n, rec, **kw)
    return head


def _mb(cur, *credited, recordings=()) -> None:
    """One release whose recordings `credited` — (gid, MB name, credited name) — share."""
    s = Slice(cur)
    c = s.credit(*((s.artist(gid, name), as_) for gid, name, as_ in credited))
    g = s.release_group(mbid(), "Comp", c)
    s.release(mbid(), "Comp", g, c, [(f"Tune {i}", 200000, r) for i, r in enumerate(recordings, 1)])


def _digest(cur, name: str, recordings) -> str:
    """The rule's digest, written out: what a head was asked with."""
    import mb_backend
    from canon import phantom
    cur.execute(mb_backend.MB_DATA_MARK_SQL)
    mark = cur.fetchone()[0]
    cur.execute("SELECT last_value || ':' || is_called FROM mbid_releases")
    released = cur.fetchone()[0]
    recs = sorted({str(r) for r in recordings if r})
    parts = [str(phantom.CREDIT_HEAD_RULE), mark, released, name.strip().lower(),
             ",".join(recs) if recs else None]
    return hashlib.md5("|".join(p for p in parts if p is not None).encode()).hexdigest()


def _state(cur, ids) -> dict:
    cur.execute("""SELECT a.id::text, a.credit_head_asked, a.last_mb_sync IS NOT NULL,
                          (SELECT array_agg(m.mbid::text ORDER BY m.mbid) FROM artist_mbids m
                            WHERE m.artist_id = a.id)
                     FROM artists a WHERE a.id = ANY(%s::uuid[])""", (list(ids),))
    return {r[0]: r[1:] for r in cur.fetchall()}


# ------------------------------------------------------------- credit heads

def test_the_credit_heads_decide_what_they_decided_on_a_dump_node(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn = node
    mike, band, ozzy, luna1, luna2, feat, shelf = (mbid() for _ in range(7))
    r_mike, r_mike2, r_band, r_ozzy, r_luna, r_ghost, r_feat, r_hqp = (mbid() for _ in range(8))
    with conn.cursor() as cur:
        _mb(cur, (mike, "Mike", "Mike"), recordings=(r_mike, r_mike2))
        _mb(cur, (band, "The Band", "Band"), recordings=(r_band,))            # by MB's own name
        _mb(cur, (ozzy, "Ozzy Osbourne", "Ozzy"), recordings=(r_ozzy,))       # by the credited name
        _mb(cur, (luna1, "Luna", "Luna"), (luna2, "Luna", "Luna"), recordings=(r_luna,))
        _mb(cur, (mbid(), "Someone", "Someone"), (feat, "Feat", "Feat"), recordings=(r_feat,))
        _mb(cur, (shelf, "Shelf", "Shelf"), recordings=(r_hqp,))

        # Mike: two slots of one recording, one of another, one with none.
        h_mike = _head(cur, " Mike ", r_mike, r_mike, r_mike2, None)
        h_band = _head(cur, "The Band", r_band)
        h_ozzy = _head(cur, "Ozzy", r_ozzy)
        h_luna = _head(cur, "Luna", r_luna)
        h_ghost = _head(cur, "Ghost", r_ghost)                              # not in MB here
        h_bare = _head(cur, "Bare", None)                                   # no recording at all
        h_feat = _head(cur, "Feat", r_feat, role="featured")
        # Engaged by an HQPlayer copy alone, never listened: still a phantom here.
        h_shelf = _head(cur, "Shelf", r_hqp, listen=None)
        cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
        endpoint = cur.fetchone()[0]
        cur.execute("""INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id)
                       SELECT at2.album_id, '/smb/shelf', 'hqplayer', %s FROM album_tracks at2
                         JOIN track_artists ta ON ta.track_id = at2.track_id
                        WHERE ta.artist_id = %s RETURNING id""", (endpoint, h_shelf))
        variant = cur.fetchone()[0]
        cur.execute("""INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path)
                       SELECT ta.track_id, %s, '/smb/shelf/01.flac' FROM track_artists ta
                        WHERE ta.artist_id = %s""", (variant, h_shelf))

        # Left out, each by one gate.
        owner = Library(cur, "Owner")
        owner.album("Own", [("Mine", 200.0)])
        cur.execute("SELECT track_id FROM media_files LIMIT 1")
        owned_track = cur.fetchone()[0]
        h_guest = _head(cur, "Guest", r_feat)                              # also on an owned file
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'featured')",
                    (owned_track, h_guest))
        cur.execute("INSERT INTO listening_history (track_id, started_at, ended_at, duration_listened, "
                    "completed, skipped) VALUES (%s, now(), now(), 200, TRUE, FALSE)", (owned_track,))
        h_held = _head(cur, "Held", r_mike)
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom')",
                    (mbid(), h_held))
        h_unheard = _head(cur, "Unheard", r_mike, listen=None)
        h_skipped = _head(cur, "Skipped", r_mike, listen=(True, True))
        h_partial = _head(cur, "Partial", r_mike, listen=(False, False))
        h_waits = _head(cur, "Waits", r_mike)
        wait_on = mbid()
        cur.execute("INSERT INTO mbws_queue (kind, mbid, priority) VALUES ('recording', %s, 1)", (wait_on,))
        cur.execute("INSERT INTO mbws_waiters (kind, mbid, subject, subject_key) "
                    "VALUES ('recording', %s, 'credit_head', %s)", (wait_on, h_waits))

    first = canonize_engaged_credit_heads()
    assert first == {"candidates": 8, "canonized": 5, "ambiguous": 1, "unresolved": 2}

    tried = {h_mike: ((r_mike, r_mike, r_mike2), [mike]), h_band: ((r_band,), [band]),
             h_ozzy: ((r_ozzy,), [ozzy]), h_luna: ((r_luna,), None), h_ghost: ((r_ghost,), None),
             h_bare: ((), None), h_feat: ((r_feat,), [feat]), h_shelf: ((r_hqp,), [shelf])}
    left = {h_guest: None, h_held: "held", h_unheard: None, h_skipped: None, h_partial: None,
            h_waits: None}
    with conn.cursor() as cur:
        names = {h_mike: " Mike ", h_band: "The Band", h_ozzy: "Ozzy", h_luna: "Luna",
                 h_ghost: "Ghost", h_bare: "Bare", h_feat: "Feat", h_shelf: "Shelf"}
        state = _state(cur, list(tried) + list(left))
        for head, (recs, anchored) in tried.items():
            assert state[head] == (_digest(cur, names[head], recs), True, anchored), names[head]
        for head in left:
            asked, synced, held = state[head]
            assert (asked, synced) == (None, False)
            assert (held is not None) == (left[head] == "held")
    assert canonize_engaged_credit_heads()["candidates"] == 0


def test_the_queue_takes_the_never_tried_first_by_name(node):
    from canon.phantom import canonize_engaged_credit_heads
    conn = node
    with conn.cursor() as cur:
        heads = {name: _head(cur, name, mbid()) for name in ("Cello", "Alto", "Drum", "Bass")}
        cur.execute("UPDATE artists SET last_mb_sync = now() - interval '1 day', "
                    "credit_head_asked = 'stale' WHERE id = %s", (heads["Alto"],))

    def taken():
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM artists WHERE id = ANY(%s::uuid[]) "
                        "AND last_mb_sync > now() - interval '1 hour' ORDER BY name", (list(heads.values()),))
            return [r[0] for r in cur.fetchall()]

    assert canonize_engaged_credit_heads(limit=2)["candidates"] == 2
    assert taken() == ["Bass", "Cello"]
    assert canonize_engaged_credit_heads(limit=1)["candidates"] == 1
    assert taken() == ["Bass", "Cello", "Drum"]


def test_without_the_dump_a_head_is_read_through_its_recordings_in_order(slice_node, monkeypatch):
    from canon import phantom
    conn, fake = slice_node
    a, b, c = sorted(mbid() for _ in range(3))
    seen = []

    def credited(artist_id, name, recordings):
        seen.append((artist_id, name, list(recordings)))
        return []

    monkeypatch.setattr(phantom, "_credited_heads", credited)
    with conn.cursor() as cur:
        head = _head(cur, "Mike", c, a, None, b, a)
        bare = _head(cur, "Bare", None)

    assert phantom.canonize_engaged_credit_heads() == {
        "candidates": 2, "canonized": 0, "ambiguous": 0, "unresolved": 2}
    assert sorted(seen) == sorted([(head, "Mike", [a, b, c]), (bare, "Bare", [])])
    with conn.cursor() as cur:
        state = _state(cur, [head, bare])
        assert state[head][0] == _digest(cur, "Mike", (a, b, c))
        assert state[bare][0] == _digest(cur, "Bare", ())


def test_without_the_dump_the_answers_decide_and_a_new_one_asks_again(slice_node):
    from canon.phantom import canonize_engaged_credit_heads
    conn, fake = slice_node
    gid, rec = mbid(), mbid()
    fake.recording(rec, "Tune 1", 200000, credit(("Mike", gid)))
    with conn.cursor() as cur:
        head = _head(cur, "Mike", rec)

    assert canonize_engaged_credit_heads().get("waiting") == 1
    with conn.cursor() as cur:
        assert _state(cur, [head])[head] == (None, False, None)
    drain()
    assert canonize_engaged_credit_heads()["canonized"] == 1
    with conn.cursor() as cur:
        assert _state(cur, [head])[head][2] == [gid]


# ------------------------------------------------------------- the name probe

def _probe_plan(cur) -> str:
    from canon.phantom import NAME_PROBE_SQL
    cur.execute("EXPLAIN (COSTS OFF) " + NAME_PROBE_SQL, {"n": ["luna", "the band"]})
    return "\n".join(r[0] for r in cur.fetchall())


def test_the_name_probe_reads_the_index(node):
    conn = node
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO mb_artist (id, gid, name, sort_name)
                       SELECT 1000000 + i, gen_random_uuid(), 'Artist ' || i, 'Artist ' || i
                         FROM generate_series(1, 20000) i""")
        cur.execute("ANALYZE mb_artist")
        plan = _probe_plan(cur)
    assert "idx_mb_artist_name_key" in plan, plan
    assert "Seq Scan" not in plan, plan


def test_the_dump_loader_drops_and_rebuilds_the_name_index(node, tmp_path):
    import dump_common
    conn = node
    ddl = dump_common.collect_index_ddl(conn, ["mb_artist"], str(tmp_path / "ddl.json"))
    made = ddl["mb_artist"]["idx_mb_artist_name_key"]
    assert made.endswith("USING btree (lower(btrim(name)))")
    with conn.cursor() as cur:
        dump_common.drop_indexes(cur, "mb_artist", ddl["mb_artist"])
        try:
            cur.execute("SELECT count(*) FROM pg_indexes WHERE indexname = 'idx_mb_artist_name_key'")
            assert cur.fetchone()[0] == 0
        finally:
            dump_common.rebuild_indexes(conn, ddl["mb_artist"], lambda _frac: None)
    with conn.cursor() as cur:
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_mb_artist_name_key'")
        assert cur.fetchone()[0] == made


def test_delta_106_is_a_no_op_on_001_and_builds_on_a_table_that_holds_rows(node):
    conn = node
    delta = (MIGRATIONS / "106_mb_artist_name_key.sql").read_text()
    with conn.cursor() as cur:
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_mb_artist_name_key'")
        made = cur.fetchone()[0]
        cur.execute(delta)
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_mb_artist_name_key'")
        assert cur.fetchone()[0] == made
        Slice(cur).artist(mbid(), "Luna")
        cur.execute("DROP INDEX idx_mb_artist_name_key")
        try:
            cur.execute(delta)
            cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_mb_artist_name_key'")
            assert cur.fetchone()[0] == made
        finally:
            cur.execute(made.replace("CREATE INDEX", "CREATE INDEX IF NOT EXISTS", 1))
