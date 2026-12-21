"""What the core's 30 s excerpts left, cleared once (PREVIEW-OUT-1,
2026-12-21): the delta 130_preview_out.sql drops the manifest's `excerpt`
column and the excerpt provider's row where no analysis names it, and
db_migrate's step `preview_out_v1` clears the stored queue's fields the
queue no longer takes, the Deezer covers albums and sessions kept (their
release group's Cover Art Archive front where the canon gave the group, else
none) and the transcode cache. Against a throwaway database built from the
migrations; the old node's shape made on it by hand."""

import json
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for _p in (REPO, REPO / "backend"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

DELTA = (REPO / "desktop/migrations/130_preview_out.sql").read_text(encoding="utf-8")
DZ = "https://cdn-images.dzcdn.net/images/cover/5718f7c81c27e0b2417e2a4c45224f8a/1000x1000-000000-80-0-0.jpg"
# The CDN's older name, as a phantom minted before 2026-06-12 carried it
DZ_OLD = "https://e-cdns-images.dzcdn.net/images/cover/0e3bf0fab4de0e5bbb1e5f4ba1cbdc49/500x500-000000-80-0-0.jpg"
DZ_LONE = "https://cdn-images.dzcdn.net/images/cover/0000000000000000000000000000000a/1000x1000-000000-80-0-0.jpg"


def _caa(rg: str) -> str:
    return f"https://coverartarchive.org/release-group/{rg}/front-500"


@pytest.fixture
def cur(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    c = conn.cursor()
    c.execute("TRUNCATE tracks, albums, listening_sessions, analysis_sources CASCADE")
    c.execute("DELETE FROM user_settings WHERE key = 'player.queue'")
    c.execute("DELETE FROM stream_providers")
    yield c
    c.execute("ALTER TABLE stream_providers DROP COLUMN IF EXISTS excerpt")
    conn.close()


def _old_providers(cur):
    """stream_providers as a node before PREVIEW-OUT-1 has it: the manifest's
    `excerpt` column, the excerpt provider's row beside the demo channel's."""
    cur.execute("ALTER TABLE stream_providers ADD COLUMN IF NOT EXISTS excerpt BOOLEAN NOT NULL DEFAULT false")
    cur.execute("INSERT INTO stream_providers (id, name, lossless, demo_limited, excerpt) VALUES "
                "('deezer_preview', 'Deezer preview', false, false, true), "
                "('youtube', 'YouTube', false, true, false)")


def _providers(cur):
    cur.execute("SELECT id FROM stream_providers ORDER BY id")
    return [r[0] for r in cur.fetchall()]


def _excerpt_column(cur) -> int:
    cur.execute("SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'stream_providers' AND column_name = 'excerpt'")
    return cur.fetchone()[0]


def test_the_delta_drops_the_column_and_the_row_no_analysis_names_and_runs_again_as_a_no_op(cur):
    assert _excerpt_column(cur) == 0                  # 001 has no such column
    cur.execute(DELTA)                                # a no-op on the schema 001 made
    _old_providers(cur)
    cur.execute(DELTA)
    assert _excerpt_column(cur) == 0 and _providers(cur) == ["youtube"]
    cur.execute(DELTA)
    assert _providers(cur) == ["youtube"]


def test_the_delta_keeps_the_row_an_analysis_names(cur):
    """None can — the enricher refused every excerpt — but a row a foreign
    key holds is never what a delta fails on."""
    _old_providers(cur)
    track = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'A Title')", (track,))
    cur.execute("INSERT INTO analysis_sources (track_id, provider_id, chromaprint, duration_seconds, "
                "is_lossless) VALUES (%s, 'deezer_preview', 'AQAAAA', 30, false)", (track,))
    cur.execute(DELTA)
    assert _excerpt_column(cur) == 0 and _providers(cur) == ["deezer_preview", "youtube"]


def _start_once(scratch_dsn, monkeypatch) -> dict:
    """db_migrate.apply_pending at a start, every step of its ledger but
    preview_out_v1 taken as done."""
    import db_migrate
    from config import settings
    from urllib.parse import urlparse
    url = urlparse(scratch_dsn)
    with monkeypatch.context() as m:
        for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                               postgres_user=url.username, postgres_password=url.password,
                               postgres_db=url.path.lstrip("/")).items():
            m.setattr(settings, key, value)
        marked = db_migrate._marked
        m.setattr(db_migrate, "_marked", lambda conn, step: (
            marked(conn, step) if step == "preview_out_v1" else True))
        return db_migrate.apply_pending()


def _album(cur, cover_url, rg=None, confidence=None) -> str:
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, cover_url, musicbrainz_id, mb_match_confidence) "
                "VALUES (%s, 'An Album', %s, %s, %s)", (album, cover_url, rg, confidence))
    return album


def _session(cur, cover_url, origin_album=None) -> str:
    session = str(uuid.uuid4())
    cur.execute("INSERT INTO listening_sessions (id, origin, cover_url, origin_album_id, started_at, ended_at) "
                "VALUES (%s, 'album', %s, %s, now() - INTERVAL '1 hour', now())",
                (session, cover_url, origin_album))
    return session


def _cover(cur, table, row):
    cur.execute(f"SELECT cover_url FROM {table} WHERE id = %s", (row,))
    return cur.fetchone()[0]


def _stored_queue():
    """A queue a node before PREVIEW-OUT-1 stored: each item as asdict wrote
    it then, with the two fields gone since — a streamed slot of the excerpt
    provider wearing a Deezer cover, a streamed slot of the demo channel, a
    file of his own a radio fill queued."""
    from playback.queue import QueueItem
    streamed = QueueItem(track_id="t1", media_file_id=None, source={"kind": "track"}, title="One",
                         artist="An Artist", album="An Album", duration_seconds=30.0, preview=True,
                         provider="deezer_preview", cover_url=DZ)
    demo = QueueItem(track_id="t2", media_file_id=None, source={"kind": "track"}, title="Two",
                     artist="An Artist", duration_seconds=200.0, preview=True, provider="youtube",
                     cover_url=_caa("f5093c06-23e3-404f-aeaa-40f72885ee3a"))
    own = QueueItem(track_id="t3", media_file_id=7, source={"kind": "file"}, title="Three",
                    artist="An Artist", duration_seconds=200.0, own_fill=True)
    items = [asdict(streamed) | {"excerpt": True, "whole": False},
             asdict(demo) | {"excerpt": False, "whole": False},
             asdict(own) | {"excerpt": False, "whole": True}]
    return {"items": items, "heard": {"index": 2, "track_id": "t2", "position": 61.0}}


def test_the_step_clears_what_the_excerpts_left_once(cur, scratch_dsn, monkeypatch, tmp_path):
    """The stored queue restores again, its slots as they were but the
    excerpt provider and its Deezer cover; an album's Deezer cover becomes
    its release group's front where the canon gave the group — never the AI
    canon's — else none, and a session's the front of the album that wore
    it, its own origin album first; the transcode cache goes, the owned
    files' copies with it (made again at their next play). Run again,
    nothing is found, and a later start does not run it."""
    import db_migrate
    from playback.queue import QueueItem
    from streaming import transcode
    rg1, rg2, rg3 = (str(uuid.uuid4()) for _ in range(3))
    bound = _album(cur, DZ, rg1, "name_exact")
    unbound = _album(cur, DZ_OLD)
    by_ai = _album(cur, DZ_LONE.replace("0a/", "0b/"), rg3, "ai")
    caa = _album(cur, _caa(rg2), rg2, "overlap_verified")
    twin = _album(cur, DZ, rg2, "user")                # wears the same address as `bound`
    s_origin = _session(cur, DZ, origin_album=twin)
    s_any = _session(cur, DZ)
    s_old = _session(cur, DZ_OLD, origin_album=unbound)
    s_lone = _session(cur, DZ_LONE)
    s_caa = _session(cur, _caa(rg2), origin_album=caa)
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('player.queue', %s::jsonb)",
                (json.dumps(_stored_queue()),))
    cache = tmp_path / "transcode_cache"
    (cache / "stream" / "0123456789abcdef0123").mkdir(parents=True)
    (cache / "stream" / "0123456789abcdef0123" / "a.ogg").write_bytes(b"ogg")
    (cache / "owned.ogg").write_bytes(b"ogg")
    monkeypatch.setattr(transcode, "_CACHE_DIR", cache)

    out = _start_once(scratch_dsn, monkeypatch)
    assert out["preview_out"] == {"queue": 1, "sessions": 4, "albums": 4, "transcodes": 2}
    assert not cache.exists()
    assert {a: _cover(cur, "albums", a) for a in (bound, unbound, by_ai, caa, twin)} == {
        bound: _caa(rg1), unbound: None, by_ai: None, caa: _caa(rg2), twin: _caa(rg2)}
    # a session with no origin album takes the first album that wore its cover, by id
    first = _caa(rg1) if bound < twin else _caa(rg2)
    assert {s: _cover(cur, "listening_sessions", s) for s in (s_origin, s_any, s_old, s_lone, s_caa)} == {
        s_origin: _caa(rg2), s_any: first, s_old: None, s_lone: None, s_caa: _caa(rg2)}
    cur.execute("SELECT value FROM user_settings WHERE key = 'player.queue'")
    stored = cur.fetchone()[0]
    assert stored["heard"] == _stored_queue()["heard"]
    restored = [QueueItem(**d) for d in stored["items"]]
    assert [(it.track_id, it.provider, it.cover_url, it.own_fill) for it in restored] == [
        ("t1", None, None, False),
        ("t2", "youtube", _caa("f5093c06-23e3-404f-aeaa-40f72885ee3a"), False),
        ("t3", None, None, True)]

    conn = psycopg2.connect(scratch_dsn)
    try:
        assert db_migrate._preview_out(conn, cache) == {"queue": 0, "sessions": 0, "albums": 0,
                                                        "transcodes": 0}
        conn.commit()
    finally:
        conn.close()
    assert "preview_out" not in _start_once(scratch_dsn, monkeypatch)
