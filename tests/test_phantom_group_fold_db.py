"""One release group, one phantom album row (B-262, CANON-SYNC-1C).

A node that minted a phantom of a release group before its seed (or a share)
brought the same group under another id held two rows of one group: the
mint's (keyed by the reconciled artist) and the imported one (keyed by its
author's). The import now folds the node's own mint into the imported row —
the canon's album merge, then the mint's tracks nothing refers to — and a
once-a-database step does the same for the pairs already standing. A group
with a copy, and a group two authors' imported rows hold, are left as they
are.

On a real PostgreSQL — the module's scratch database, the pool and the
SQLAlchemy sessions pointed at it (test_tracklist_source's fixtures).
"""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from tests.test_tracklist_source import cur, library  # noqa: E402,F401
from uuid_utils import track_uuid  # noqa: E402

TITLES = ["Hikari", "Kaze", "Umi"]
SIG = "cd" * 64
KEY = "ab" * 32


def _mint(cur, group, artist_name="Hosono Haruomi", titles=TITLES):
    """This node's own phantom mint of `group`: no copy, not imported."""
    artist, album = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, artist_name))
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Hosono House', %s)",
                (album, group))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (album, artist))
    tracks = []
    for n, t in enumerate(titles, 1):
        tid = str(track_uuid(t, artist_name))
        tracks.append(tid)
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s) ON CONFLICT DO NOTHING", (tid, t))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary') "
                    "ON CONFLICT DO NOTHING", (tid, artist))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position) VALUES (%s, %s, 1, %s)",
                    (album, tid, n))
    return album, tracks


def _listen(cur, track):
    cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                "VALUES (%s, now(), true, 'sautium')", (track,))


def _structural(group, artist_name="細野晴臣", titles=TITLES, picked=True):
    """A seed's (or a share's) rows of the group, keyed by its author's credit."""
    artist, album = str(uuid.uuid4()), str(uuid.uuid4())
    tracks = [str(track_uuid(t, artist_name)) for t in titles]
    return album, tracks, {
        "artists": [{"id": artist, "name": artist_name}],
        "albums": [{"id": album, "title": "Hosono House", "musicbrainz_id": group,
                    "author_pubkey": KEY, "signature": SIG}],
        "tracks": [{"id": t, "title": title} for t, title in zip(tracks, titles)],
        "album_tracks": [{"album_id": album, "track_id": t, "disc": 1, "position": n,
                          "author_pubkey": KEY, "signature": SIG}
                         for n, t in enumerate(tracks, 1)],
        "track_artists": [{"track_id": t, "artist_id": artist, "role": "primary"} for t in tracks],
        "album_artists": [{"album_id": album, "artist_id": artist, "role": "primary"}],
        "seed_picks": [{"album_id": album, "tier": 1, "rank": 1}] if picked else [],
    }


def _insert(dsn, structural):
    import seed_import
    conn = psycopg2.connect(dsn)
    try:
        seed_import.insert_structural(conn, structural)
    finally:
        conn.close()


def _share(dsn, monkeypatch, objects, cancel=None):
    """share.apply_import over `objects` as read_export would give them (the
    verify pass's plan stood in: what it reads is the file's signature)."""
    import share
    monkeypatch.setattr(share, "plan_import", lambda path, db_dsn, progress=None: {
        "phantom_layer_off": False, "needs_confirm": False, "summary": {"tracks": 0}, "have": {}})
    monkeypatch.setattr(share, "read_export", lambda path: iter(objects))
    return share.apply_import(Path("share.sautium-share"), dsn, cancel=cancel)


def _sections(s, split_slots_at=None):
    """A share's structural sections in FK order, the slots in two lines."""
    slots = s["album_tracks"]
    lines = [slots[:split_slots_at], slots[split_slots_at:]] if split_slots_at else [slots]
    return ([{"section": "artists", "rows": s["artists"]}, {"section": "albums", "rows": s["albums"]},
             {"section": "tracks", "rows": s["tracks"]}]
            + [{"section": "album_tracks", "rows": line} for line in lines]
            + [{"section": "track_artists", "rows": s["track_artists"]},
               {"section": "album_artists", "rows": s["album_artists"]}])


def _group_rows(cur, group):
    cur.execute("SELECT id::text AS id, imported, signature FROM albums WHERE musicbrainz_id = %s "
                "ORDER BY id", (group,))
    return cur.fetchall()


def _slots(cur, album):
    cur.execute("SELECT position, track_id::text AS t, signature FROM album_tracks "
                "WHERE album_id = %s ORDER BY position", (album,))
    return [(r["position"], r["t"], r["signature"]) for r in cur.fetchall()]


def _exists(cur, track):
    cur.execute("SELECT 1 FROM tracks WHERE id = %s", (track,))
    return cur.fetchone() is not None


def test_a_seed_landing_beside_the_nodes_own_mint_takes_its_place(cur, library, scratch_dsn):
    group = str(uuid.uuid4())
    mint, mint_tracks = _mint(cur, group)
    _listen(cur, mint_tracks[1])
    seed, seed_tracks, structural = _structural(group)
    _insert(scratch_dsn, structural)
    rows = _group_rows(cur, group)
    assert [(r["id"], r["imported"], r["signature"]) for r in rows] == [(seed, True, SIG)]
    assert _slots(cur, seed) == [(n, t, SIG) for n, t in enumerate(seed_tracks, 1)]
    cur.execute("SELECT album_id::text AS a FROM seed_picks WHERE album_id IN (%s, %s)", (seed, mint))
    assert [r["a"] for r in cur.fetchall()] == [seed]
    # the mint's listened track stays with its listen; the others had nothing
    assert _exists(cur, mint_tracks[1])
    cur.execute("SELECT count(*) AS n FROM listening_history WHERE track_id = %s", (mint_tracks[1],))
    assert cur.fetchone()["n"] == 1
    assert not _exists(cur, mint_tracks[0]) and not _exists(cur, mint_tracks[2])


def test_a_mint_after_the_seed_finds_the_seeds_row(cur, library, scratch_dsn, monkeypatch):
    """Today's order, pinned: the mint's lookup by group finds the imported
    row (a row with a copy first, then an imported one, then by id) and
    only links its artist to it."""
    import discography
    group = str(uuid.uuid4())
    seed, _, structural = _structural(group)
    _insert(scratch_dsn, structural)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Hosono Haruomi')", (artist,))
    album, inserted = discography._upsert_phantom_album(
        artist, "Hosono Haruomi", {"rg_mbid": group, "title": "Hosono House", "first_year": 1973},
        None, [group])
    assert (album, inserted) == (seed, False)
    assert [r["id"] for r in _group_rows(cur, group)] == [seed]


def test_the_group_lookup_takes_the_imported_row_before_a_mint(cur, library, scratch_dsn):
    """Mints written first (the heap's first rows), the imported row after
    them — as an import before the fold left them: the lookup still finds
    the imported one."""
    import discography
    group = str(uuid.uuid4())
    for _ in range(3):
        _mint(cur, group, artist_name=f"Hosono {uuid.uuid4().hex[:6]}")
    seed = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) VALUES (%s, 'Hosono House', %s, true)",
                (seed, group))
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Hosono Haruomi')", (artist,))
    album, _ = discography._upsert_phantom_album(
        artist, "Hosono Haruomi", {"rg_mbid": group, "title": "Hosono House"}, None, [group])
    assert album == seed


def test_a_share_import_folds_once_every_slot_of_the_album_is_in(cur, library, scratch_dsn, monkeypatch):
    """The share import gives each section on its own, in FK order, a
    section in lines of 500 rows — one album's slots may straddle two. The
    fold waits for the last: the author's slots hold every position, the
    third included, which a fold after the first line would have filled
    with the mint's."""
    group = str(uuid.uuid4())
    mint, _ = _mint(cur, group)
    shared, shared_tracks, s = _structural(group, picked=False)
    _share(scratch_dsn, monkeypatch, _sections(s, split_slots_at=2))
    assert [r["id"] for r in _group_rows(cur, group)] == [shared]
    assert _slots(cur, shared) == [(n, t, SIG) for n, t in enumerate(shared_tracks, 1)]


def test_a_share_import_cut_short_in_its_analysis_has_folded_already(cur, library, scratch_dsn,
                                                                    monkeypatch):
    """The structural sections end where the envelopes begin: the fold is
    made there, so a cancel during the long analysis import leaves one row,
    as nothing would fold the pair later (the step runs once a database)."""
    import threading
    import share
    group = str(uuid.uuid4())
    _mint(cur, group)
    shared, _, s = _structural(group, picked=False)
    cancel = threading.Event()

    def objects():
        yield from _sections(s)
        yield {"envelope": "segments", "data": {"items": []}}
        cancel.set()
        yield {"envelope": "segments", "data": {"items": []}}
    with pytest.raises(share.ShareError):
        _share(scratch_dsn, monkeypatch, objects(), cancel=cancel)
    assert [r["id"] for r in _group_rows(cur, group)] == [shared]


def test_a_group_with_a_copy_is_left_as_it_is(cur, library, scratch_dsn):
    group = str(uuid.uuid4())
    owned, _ = _mint(cur, group)
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/music/hosono')",
                (owned,))
    seed, _, structural = _structural(group)
    _insert(scratch_dsn, structural)
    assert {r["id"] for r in _group_rows(cur, group)} == {owned, seed}


def test_a_group_two_authors_hold_is_left_as_it_is(cur, library, scratch_dsn):
    group = str(uuid.uuid4())
    mint, _ = _mint(cur, group)
    first, _, structural = _structural(group)
    other, _, again = _structural(group, artist_name="Haruomi Hosono", picked=False)
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) VALUES (%s, 'Hosono House', %s, true)",
                (other, group))
    _insert(scratch_dsn, structural)
    assert {r["id"] for r in _group_rows(cur, group)} == {mint, first, other}


def test_the_step_folds_the_pairs_standing_and_a_second_run_does_nothing(cur, library):
    import db_migrate
    group = str(uuid.uuid4())
    seed = str(uuid.uuid4())
    # the pair as an import before the fold left it: both rows standing (the
    # imported row's tracklist never came, so the mint's slots move to it)
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported, author_pubkey, signature) "
                "VALUES (%s, 'Hosono House', %s, true, %s, %s)", (seed, group, KEY, SIG))
    mint, mint_tracks = _mint(cur, group)
    assert db_migrate._fold_phantom_groups()["pairs"] == 1
    assert [r["id"] for r in _group_rows(cur, group)] == [seed]
    assert [(n, t) for n, t, _ in _slots(cur, seed)] == list(enumerate(mint_tracks, 1))
    assert db_migrate._fold_phantom_groups()["pairs"] == 0
