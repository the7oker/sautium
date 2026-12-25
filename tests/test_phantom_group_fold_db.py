"""One release group, one phantom album row (B-262, CANON-SYNC-1C).

A node that minted a phantom of a release group before its seed (or a share)
brought the same group under another id held two rows of one group: the
mint's (keyed by the reconciled artist) and the imported one (keyed by its
author's). The import now folds the node's own mint into the imported row —
the canon's album merge, then the mint's tracks nothing refers to — and a
once-a-database step does the same for the pairs already standing. A group
with a copy, and a group two authors' imported rows hold, are left as they
are by the import. Where the imported row holds a tracklist the mint's
slots are dropped, not moved, and a second step drops those an earlier fold
had moved (B-267 (a)); no merge or lookup writes the group, confidence or
year of a row another author gave (B-267 (b),
canon.identity.AUTHORED_ELSEWHERE).

Since B-519 (CANON-COLLAB-ROW-1) that fold is one case of one rule
(discography.fold_group_rows): every row of this node's own with no copy
folds into the row that stands for its group — an owned album the canon
bound to it first —, never an edition the owner holds, a row another author
gave, a seed pick, or one the AI canon grouped; its artist links never land
on an owned album, and a slot of a recording the keeper holds brings its
track along.

Since CANON-LOWS-1 (B-641, S3) two groups that only share a title are never
mixed where an artist's merge brings both to one id, and an album another
artist's name keys keeps its id when this one is renamed.

On a real PostgreSQL — the module's scratch database, the pool and the
SQLAlchemy sessions pointed at it (test_copy_removal_db's fixtures).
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

from tests.test_copy_removal_db import cur, library  # noqa: E402,F401
from uuid_utils import NAMESPACE, normalize_key, track_uuid  # noqa: E402

TITLES = ["Hikari", "Kaze", "Umi"]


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
        "albums": [{"id": album, "title": "Hosono House", "musicbrainz_id": group}],
        "tracks": [{"id": t, "title": title} for t, title in zip(tracks, titles)],
        "album_tracks": [{"album_id": album, "track_id": t, "disc": 1, "position": n}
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
        "phantom_layer_off": False, "needs_confirm": False, "summary": {"analysed_tracks": 0}, "have": {}, "misnamed": {},
        "ai": set()})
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
    cur.execute("SELECT id::text AS id, imported FROM albums WHERE musicbrainz_id = %s "
                "ORDER BY id", (group,))
    return cur.fetchall()


def _slots(cur, album):
    """(position, track, imported): the author's slots are the imported ones."""
    cur.execute("SELECT position, track_id::text AS t, imported FROM album_tracks "
                "WHERE album_id = %s ORDER BY position", (album,))
    return [(r["position"], r["t"], r["imported"]) for r in cur.fetchall()]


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
    assert [(r["id"], r["imported"]) for r in rows] == [(seed, True)]
    assert _slots(cur, seed) == [(n, t, True) for n, t in enumerate(seed_tracks, 1)]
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
    assert _slots(cur, shared) == [(n, t, True) for n, t in enumerate(shared_tracks, 1)]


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
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) "
                "VALUES (%s, 'Hosono House', %s, true)", (seed, group))
    mint, mint_tracks = _mint(cur, group)
    assert db_migrate._fold_phantom_groups()["pairs"] == 1
    assert [r["id"] for r in _group_rows(cur, group)] == [seed]
    assert [(n, t) for n, t, _ in _slots(cur, seed)] == list(enumerate(mint_tracks, 1))
    assert db_migrate._fold_phantom_groups()["pairs"] == 0


# --- B-267 (a): where the imported row holds a tracklist, the mint's slots go

def test_a_mint_of_another_release_leaves_no_slot_beside_the_authors_tracklist(cur, library, scratch_dsn):
    """The mint picked a release of four tracks, the seed's of three: the
    fourth slot does not move into the imported row, its track goes with
    nothing on it, and a mint's track a listen holds stays a track."""
    group = str(uuid.uuid4())
    mint, mint_tracks = _mint(cur, group, titles=TITLES + ["Bonus"])
    _listen(cur, mint_tracks[3])
    seed, seed_tracks, structural = _structural(group)
    _insert(scratch_dsn, structural)
    assert [r["id"] for r in _group_rows(cur, group)] == [seed]
    assert _slots(cur, seed) == [(n, t, True) for n, t in enumerate(seed_tracks, 1)]
    assert _exists(cur, mint_tracks[3])
    assert not any(_exists(cur, t) for t in mint_tracks[:3])


def test_a_mint_beside_an_imported_row_with_no_tracklist_still_gives_it_its_slots(cur, library):
    import seed_import
    from database import session_on
    group, seed = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) VALUES (%s, 'Hosono House', %s, true)",
                (seed, group))
    _, mint_tracks = _mint(cur, group)
    db = session_on(cur.connection)
    try:
        st = seed_import.fold_phantom_mints(db)
    finally:
        cur.connection.commit()
        db.close()
    assert (st["pairs"], st["slots_dropped"]) == (1, 0)
    assert [(n, t) for n, t, _ in _slots(cur, seed)] == list(enumerate(mint_tracks, 1))


def _folded_before(cur, group, extra_listened=True):
    """An imported row as 0.3.4's fold left it: the author's three slots
    and the mint's fourth, moved in at the position the author's lacked."""
    author = f"細野晴臣 {uuid.uuid4().hex[:6]}"
    seed = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) "
                "VALUES (%s, 'Hosono House', %s, true)", (seed, group))
    tracks = []
    for n, t in enumerate(TITLES + ["Bonus"], 1):
        tid = str(track_uuid(t, author))
        tracks.append(tid)
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, t))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, imported) "
                    "VALUES (%s, %s, 1, %s, %s)", (seed, tid, n, n <= 3))
    if extra_listened:
        _listen(cur, tracks[3])
    return seed, tracks


def test_the_step_drops_the_slots_an_earlier_fold_moved_and_a_second_run_does_nothing(cur, library):
    import db_migrate
    seed, tracks = _folded_before(cur, str(uuid.uuid4()))
    other, other_tracks = _folded_before(cur, str(uuid.uuid4()), extra_listened=False)
    assert db_migrate._drop_folded_mint_slots() == {"slots_dropped": 2, "tracks_removed": 1}
    assert _slots(cur, seed) == [(n, t, True) for n, t in enumerate(tracks[:3], 1)]
    assert _slots(cur, other) == [(n, t, True) for n, t in enumerate(other_tracks[:3], 1)]
    assert _exists(cur, tracks[3]) and not _exists(cur, other_tracks[3])
    assert db_migrate._drop_folded_mint_slots() == {"slots_dropped": 0, "tracks_removed": 0}


def test_the_step_leaves_a_copys_slots_and_a_tracklist_of_the_nodes_own(cur, library):
    """An imported album the owner holds a copy of keeps its slots; one whose
    tracklist is all the node's own (its author gave none) keeps it."""
    import db_migrate
    owned, _ = _folded_before(cur, str(uuid.uuid4()), extra_listened=False)
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/music/hosono')", (owned,))
    group, seed = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) VALUES (%s, 'Hosono House', %s, true)",
                (seed, group))
    _, mint_tracks = _mint(cur, group)
    cur.execute("UPDATE album_tracks SET album_id = %s WHERE track_id = ANY(%s::uuid[])", (seed, mint_tracks))
    assert db_migrate._drop_folded_mint_slots()["slots_dropped"] == 0
    assert len(_slots(cur, owned)) == 4 and len(_slots(cur, seed)) == 3


def test_the_step_leaves_a_tracklist_minted_before_the_authors_slots_arrived(cur, library):
    """The node minted its four slots on the imported row while it held none;
    the author's tracklist then landed only where the node's left a place
    (its first three positions refused): the author's has holes, and the
    node's slots stay."""
    import db_migrate
    seed, tracks = _folded_before(cur, str(uuid.uuid4()), extra_listened=False)
    cur.execute("UPDATE album_tracks SET imported = (position = 4) WHERE album_id = %s", (seed,))
    assert db_migrate._drop_folded_mint_slots()["slots_dropped"] == 0
    assert len(_slots(cur, seed)) == 4


def test_the_step_reads_an_authors_disc_with_a_pregap_whole(cur, library):
    import db_migrate
    seed, tracks = _folded_before(cur, str(uuid.uuid4()), extra_listened=False)
    cur.execute("UPDATE album_tracks SET position = position - 1 WHERE album_id = %s AND imported", (seed,))
    cur.execute("UPDATE album_tracks SET position = 3 WHERE album_id = %s AND NOT imported", (seed,))
    assert db_migrate._drop_folded_mint_slots()["slots_dropped"] == 1
    assert [t for _, t, _ in _slots(cur, seed)] == tracks[:3]


def test_the_step_leaves_a_tracklist_beside_an_authors_pregap_alone(cur, library):
    """The node's tracklist took every place the author's held but its
    pregap: the author's slot at 0 alone landed, which is no whole
    tracklist (round 3)."""
    import db_migrate
    seed, _ = _folded_before(cur, str(uuid.uuid4()), extra_listened=False)
    cur.execute("UPDATE album_tracks SET imported = (position = 1) WHERE album_id = %s", (seed,))
    cur.execute("UPDATE album_tracks SET position = 0 WHERE album_id = %s AND imported", (seed,))
    assert db_migrate._drop_folded_mint_slots()["slots_dropped"] == 0
    assert len(_slots(cur, seed)) == 4


# --- B-267 (b): a row another author gave keeps its group, confidence and year

def test_a_fold_into_an_authors_row_with_no_year_leaves_it_none(cur, library, scratch_dsn):
    group = str(uuid.uuid4())
    mint, _ = _mint(cur, group)
    cur.execute("UPDATE albums SET release_year = 1973, mb_match_confidence = 'overlap_verified', "
                "cover_url = 'https://example.invalid/front' WHERE id = %s", (mint,))
    seed, _, structural = _structural(group)
    _insert(scratch_dsn, structural)
    cur.execute("SELECT release_year, mb_match_confidence, musicbrainz_id::text AS g, cover_url "
                "FROM albums WHERE id = %s", (seed,))
    r = cur.fetchone()
    assert (r["release_year"], r["mb_match_confidence"], r["g"]) == (None, None, group)
    assert r["cover_url"] == "https://example.invalid/front"      # not the author's word: filled


def test_a_merge_into_the_nodes_own_row_still_fills_its_blanks(cur, library):
    from canon.identity import _update_album_uuid
    from database import session_on
    group = str(uuid.uuid4())
    a, _ = _mint(cur, group)
    b, _ = _mint(cur, str(uuid.uuid4()), artist_name="Haruomi Hosono", titles=["Other"])
    cur.execute("UPDATE albums SET release_year = 1973 WHERE id = %s", (a,))
    cur.execute("UPDATE albums SET musicbrainz_id = NULL WHERE id = %s", (b,))
    db = session_on(cur.connection)
    try:
        _update_album_uuid(db, a, b)
    finally:
        cur.connection.commit()
        db.close()
    cur.execute("SELECT release_year, musicbrainz_id::text AS g FROM albums WHERE id = %s", (b,))
    assert tuple(cur.fetchone().values()) == (1973, group)


def test_the_lookups_refresh_writes_no_year_into_an_authors_row(cur, library, scratch_dsn):
    import discography
    group = str(uuid.uuid4())
    seed, _, structural = _structural(group)
    _insert(scratch_dsn, structural)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Hosono Haruomi')", (artist,))
    album, _ = discography._upsert_phantom_album(
        artist, "Hosono Haruomi", {"rg_mbid": group, "title": "Hosono House", "first_year": 1973},
        None, [group])
    assert album == seed
    cur.execute("SELECT release_year FROM albums WHERE id = %s", (seed,))
    assert cur.fetchone()["release_year"] is None


def test_an_authors_row_at_the_name_key_is_never_rebound_to_another_group(cur, library, scratch_dsn):
    """The mint's name-keyed id collides with an imported row of another
    group: the row stays its author's (not rebound) and the group is not
    minted under that id."""
    import discography
    from uuid_utils import album_uuid
    group, other = str(uuid.uuid4()), str(uuid.uuid4())
    aid = str(album_uuid("Hosono House", "Hosono Haruomi"))
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) "
                "VALUES (%s, 'Hosono House', %s, true)", (aid, other))
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Hosono Haruomi')", (artist,))
    assert discography._upsert_phantom_album(
        artist, "Hosono Haruomi", {"rg_mbid": group, "title": "Hosono House", "first_year": 1973},
        None, [group]) == (None, False)
    cur.execute("SELECT musicbrainz_id::text AS g, release_year FROM albums WHERE id = %s", (aid,))
    assert tuple(cur.fetchone().values()) == (other, None)


# ── a group the AI canon gave (AI-CANON-ALBUM: display-only) ──────────────

def test_a_merge_keeps_no_group_the_ai_gave_over_one_the_other_row_holds(cur, library):
    """Two rows meet in an identity merge: the target holds a group the AI
    canon gave, the other one MusicBrainz's genres came with. The merged row
    takes the other's group, so those genres stay with the group they came
    from."""
    from canon.identity import _update_album_uuid
    from database import session_on
    held, judged = str(uuid.uuid4()), str(uuid.uuid4())
    a, _ = _mint(cur, held)
    b, _ = _mint(cur, judged, artist_name="Haruomi Hosono", titles=["Other"])
    cur.execute("UPDATE albums SET mb_match_confidence = 'overlap_verified' WHERE id = %s", (a,))
    cur.execute("UPDATE albums SET mb_match_confidence = 'ai' WHERE id = %s", (b,))
    genre = str(uuid.uuid4())
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'city pop')", (genre,))
    cur.execute("INSERT INTO album_genres (album_id, genre_id, source, count) VALUES (%s, %s, 'mb', 3)",
                (a, genre))
    db = session_on(cur.connection)
    try:
        _update_album_uuid(db, a, b)
    finally:
        cur.connection.commit()
        db.close()
    cur.execute("SELECT musicbrainz_id::text AS g, mb_match_confidence::text AS c FROM albums WHERE id = %s",
                (b,))
    assert tuple(cur.fetchone().values()) == (held, "overlap_verified")
    cur.execute("SELECT source FROM album_genres WHERE album_id = %s", (b,))
    assert [r["source"] for r in cur.fetchall()] == ["mb"]


# (one group or two, the target's confidence, the other's, which row's pair
# the merge keeps)
@pytest.mark.parametrize("same, target, other, kept", [
    (False, None, "ai", "target"),              # the mint's group never ends under the other's 'ai'
    (False, None, "overlap_verified", "target"),
    (False, "positional", None, "target"),
    (False, "user", "overlap_verified", "target"),
    (False, "overlap_verified", "positional", "target"),
    (False, "ai", None, "other"),               # a judgment yields to the mint's group, its blank too
    (False, "ai", "positional", "other"),
    (False, "ai", "ai", "target"),
    (False, "no group", "positional", "other"), # a target with no group takes the other's pair whole
    (False, "an author's", "overlap_verified", "target"),
    (True, None, "overlap_verified", "other"),  # a copy re-ided onto its group's mint keeps its label
    (True, None, "user", "other"),
    (True, "positional", "user", "target"),
    (True, "an author's", "overlap_verified", "target"),  # another author's row is as it came
])
def test_a_merge_keeps_one_rows_group_with_its_own_confidence(cur, library, same, target, other, kept):
    """B-436: a group and its confidence are one row's pair — the confidence
    names the tier that bound that group ("a binding names its matcher"):
    the target's where it holds a group, unless it is the AI canon's and the
    other row holds one on other grounds, or both hold the same group and
    only the other names its matcher; else the other row's."""
    from canon.identity import _update_album_uuid
    from database import session_on
    groups = {"target": str(uuid.uuid4())}
    groups["other"] = groups["target"] if same else str(uuid.uuid4())
    b, _ = _mint(cur, groups["target"])
    a, _ = _mint(cur, groups["other"], artist_name="Haruomi Hosono", titles=["Other"])
    if target == "no group":
        cur.execute("UPDATE albums SET musicbrainz_id = NULL WHERE id = %s", (b,))
    elif target == "an author's":
        cur.execute("UPDATE albums SET imported = true WHERE id = %s", (b,))
    else:
        cur.execute("UPDATE albums SET mb_match_confidence = %s WHERE id = %s", (target, b))
    cur.execute("UPDATE albums SET mb_match_confidence = %s WHERE id = %s", (other, a))
    db = session_on(cur.connection)
    try:
        _update_album_uuid(db, a, b)
    finally:
        cur.connection.commit()
        db.close()
    cur.execute("SELECT musicbrainz_id::text AS g, mb_match_confidence::text AS c FROM albums WHERE id = %s",
                (b,))
    pair = {"target": (groups["target"], None if target == "an author's" else target),
            "other": (groups["other"], other)}[kept]
    assert tuple(cur.fetchone().values()) == pair


# (one group or two, the target's confidence, the other's, whether they are two
# records that only share a title)
@pytest.mark.parametrize("same, target, other, apart", [
    (False, "overlap_verified", None, True),    # his Live, and the listed one another record of his
    (False, None, None, True),
    (False, None, "positional", True),
    (False, "ai", None, False),                 # a judgment is no evidence of two records
    (False, "positional", "ai", False),
    (True, "overlap_verified", None, False),
    (None, None, "overlap_verified", False),    # a target with no group is any record of the title
])
def test_two_records_of_one_title_meeting_in_one_id_are_not_mixed(cur, library, same, target, other, apart):
    """CANON-LOWS-1 (B-641, S3): "Live" of two groups under one name. The row
    that stays keeps its own slots, artists, genres and year, never the free
    places of the other's; what is the owner's — a session, a refusal, a
    rating, a listen — follows either way."""
    from canon.identity import _update_album_uuid
    from database import session_on
    b, b_tracks = _mint(cur, str(uuid.uuid4()))
    a, a_tracks = _mint(cur, str(uuid.uuid4()), artist_name="Haruomi Hosono",
                        titles=["One", "Two", "Three", "Four", "Five"])
    cur.execute("UPDATE albums SET musicbrainz_id = CASE WHEN %s THEN (SELECT musicbrainz_id FROM albums WHERE id = %s) "
                "WHEN %s IS NULL THEN NULL ELSE musicbrainz_id END, mb_match_confidence = %s WHERE id = %s",
                (bool(same), a, same, target, b))
    cur.execute("UPDATE albums SET mb_match_confidence = %s, release_year = 1973, user_rating = 4 WHERE id = %s",
                (other, a))
    genre = str(uuid.uuid4())
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'city pop')", (genre,))
    cur.execute("INSERT INTO album_genres (album_id, genre_id, source, count) VALUES (%s, %s, 'mb', 3)", (a, genre))
    cur.execute("INSERT INTO ai_album_refusals (album_id, mbid) VALUES (%s, %s)", (a, str(uuid.uuid4())))
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id) VALUES ('album', %s)", (a,))
    _listen(cur, a_tracks[4])
    db = session_on(cur.connection)
    try:
        _update_album_uuid(db, a, b)
    finally:
        cur.connection.commit()
        db.close()
    cur.execute("SELECT track_id::text AS t FROM album_tracks WHERE album_id = %s ORDER BY position", (b,))
    assert [r["t"] for r in cur.fetchall()] == b_tracks + ([] if apart else a_tracks[3:])
    cur.execute("SELECT ar.name FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id "
                "WHERE aa.album_id = %s ORDER BY 1", (b,))
    assert [r["name"] for r in cur.fetchall()] == ["Hosono Haruomi"] if apart else ["Haruomi Hosono", "Hosono Haruomi"]
    cur.execute("SELECT release_year, user_rating::float AS rating, "
                "(SELECT count(*) FROM album_genres WHERE album_id = al.id) AS genres, "
                "(SELECT count(*) FROM ai_album_refusals WHERE album_id = al.id) AS refusals, "
                "(SELECT count(*) FROM listening_sessions WHERE origin_album_id = al.id) AS sessions "
                "FROM albums al WHERE id = %s", (b,))
    assert tuple(cur.fetchone().values()) == ((None, 4.0, 0, 1, 1) if apart else (1973, 4.0, 1, 1, 1))
    # the other record's tracks nothing holds went with its slots; the heard one stays
    cur.execute("SELECT id::text AS t FROM tracks WHERE id = ANY(%s::uuid[])", (a_tracks,))
    assert {r["t"] for r in cur.fetchall()} == ({a_tracks[4]} if apart else set(a_tracks))


def _by_merge(db, source, name):
    from canon.identity import recanonicalize_artist
    recanonicalize_artist(db, source, name)


def _by_split(db, source, name):
    from sqlalchemy import text
    from canon.split import normalize_compound_artist
    was = db.execute(text("SELECT name FROM artists WHERE id = :a"), {"a": source}).scalar()
    normalize_compound_artist(db, source, was, [name, "Cid"])


def _by_cleaning(db, source, name):
    from canon.migrations import _clean_all_artist_names
    _clean_all_artist_names(db)


def _record(cur, album) -> dict:
    """What an album's row says of its record."""
    cur.execute("""
        SELECT title, title_latin, release_year, label, catalog_number, total_tracks, cover_url, imported,
               musicbrainz_id::text AS mbid, mb_match_confidence::text AS confidence,
               ARRAY(SELECT s.disc || '.' || s.position || ' ' || t.title FROM album_tracks s
                       JOIN tracks t ON t.id = s.track_id WHERE s.album_id = al.id ORDER BY s.disc, s.position) AS slots,
               ARRAY(SELECT ar.name || ' ' || aa.role FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id
                      WHERE aa.album_id = al.id ORDER BY 1) AS artists,
               ARRAY(SELECT g.name FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                      WHERE ag.album_id = al.id AND ag.source = 'mb' ORDER BY 1) AS genres,
               ARRAY(SELECT d.summary FROM album_descriptions d WHERE d.album_id = al.id ORDER BY 1) AS descriptions
          FROM albums al WHERE id = %s""", (album,))
    return dict(cur.fetchone())


def _two_records(cur) -> tuple:
    """Two rows of one title, each with all it may say: "his" three songs and
    bound, the listed record's five, bound by nobody."""
    his, his_tracks = _mint(cur, str(uuid.uuid4()))
    listed, listed_tracks = _mint(cur, str(uuid.uuid4()), artist_name="Haruomi Hosono",
                                  titles=["Uno", "Due", "Tre", "Quattro", "Cinque"])
    for album, title, year, genre, confidence in ((his, "Hosono House", 1973, "city pop", "overlap_verified"),
                                                  (listed, "HOSONO HOUSE", 2019, "electronic", None)):
        cur.execute("UPDATE albums SET title = %s, title_latin = %s, release_year = %s, label = %s, total_tracks = %s, "
                    "catalog_number = %s, cover_url = 'https://covers/' || musicbrainz_id, mb_match_confidence = %s "
                    "WHERE id = %s", (title, title, year, f"Label {year}", year % 10, f"No. {year}", confidence, album))
        cur.execute("INSERT INTO genres (id, name) VALUES (gen_random_uuid(), %s) RETURNING id", (genre,))
        cur.execute("INSERT INTO album_genres (album_id, genre_id, source, count) VALUES (%s, %s, 'mb', 3)",
                    (album, cur.fetchone()["id"]))
        cur.execute("INSERT INTO album_descriptions (album_id, source, summary) VALUES (%s, 'lastfm', %s)",
                    (album, f"Of {year}"))
    return (his, his_tracks), (listed, listed_tracks)


@pytest.mark.parametrize("his_goes", (True, False), ids=("into the listed row", "the listed row into it"))
@pytest.mark.parametrize("copies, word, kept", [
    (("his",), None, "his"),                    # matched to his copy, whichever row the merge deletes
    (("his", "listed"), None, "target"),
    ((), None, "target"),
    (("his",), "an author's", "target"),        # another author's row is as it came
    (("his",), "the tags'", "target"),          # his copy says another title now
])
def test_of_two_records_the_one_with_the_copies_stays_whichever_row_goes(cur, library, copies, word, kept, his_goes):
    """CANON-LOWS-1 (B-641, S3): one record stays, whole — slots, artists,
    genres, year, cover, title and group — never one's group over the other's
    copies (B-640, S2)."""
    from canon.identity import _update_album_uuid
    from database import session_on
    rows = dict(zip(("his", "listed"), _two_records(cur)))
    for who in copies:
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s)", (rows[who][0], f"/m/{who}"))
    old, new = ("his", "listed") if his_goes else ("listed", "his")
    if word == "an author's":
        cur.execute("UPDATE albums SET imported = true WHERE id = %s", (rows[new][0],))
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id) VALUES ('album', %s)", (rows[old][0],))
    stays = new if kept == "target" else kept
    before = _record(cur, rows[stays][0])
    db = session_on(cur.connection)
    try:
        _update_album_uuid(db, rows[old][0], rows[new][0], retagged=word == "the tags'")
    finally:
        cur.connection.commit()
        db.close()
    assert _record(cur, rows[new][0]) == before
    cur.execute("SELECT id::text AS id, (SELECT count(*) FROM album_variants WHERE album_id = al.id) AS copies, "
                "(SELECT count(*) FROM listening_sessions WHERE origin_album_id = al.id) AS sessions FROM albums al")
    assert [tuple(r.values()) for r in cur.fetchall()] == [(rows[new][0], len(copies), 1)]
    cur.execute("SELECT id::text AS t FROM tracks")
    assert {r["t"] for r in cur.fetchall()} == set(rows[stays][1])


@pytest.mark.parametrize("was, by", (("Bob K", _by_merge), ("Bob Kay & Various Artists", _by_cleaning)),
                         ids=("merge", "cleaning"))
@pytest.mark.parametrize("his", ("the old name", "the right one"))
def test_an_artists_two_rows_meet_and_his_copys_record_stays(cur, library, was, by, his):
    """The album his files are of stands under either of his two names, and a
    listed one of the title under the other."""
    import database
    from uuid_utils import album_uuid, artist_uuid
    want = None
    for name, owned in ((was, his == "the old name"), ("Bob Kay", his != "the old name")):
        artist, album = str(artist_uuid(name)), str(album_uuid("Live", name))
        songs = ("Mine 1", "Mine 2") if owned else ("Theirs 1", "Theirs 2", "Theirs 3")
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence, release_year) VALUES "
                    "(%s, 'Live', %s, %s, %s)", (album, str(uuid.uuid4()), "overlap_verified" if owned else None,
                                                 1973 if owned else 2019))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (album, artist))
        for n, song in enumerate(songs, 1):
            track = str(track_uuid(song, name))
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, song))
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (track, artist))
            cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position) VALUES (%s, %s, 1, %s)",
                        (album, track, n))
        if owned:
            cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m/live')", (album,))
            want = {**_record(cur, album), "artists": ["Bob Kay primary"]}
    with database.SessionLocal() as db:
        by(db, str(artist_uuid(was)), "Bob Kay")
        db.commit()
    cur.execute("SELECT id::text AS id FROM albums")
    assert [r["id"] for r in cur.fetchall()] == [str(album_uuid("Live", "Bob Kay"))]
    assert _record(cur, str(album_uuid("Live", "Bob Kay"))) == want
    cur.execute("SELECT count(*) AS n FROM tracks WHERE title LIKE 'Theirs%'")
    assert cur.fetchone()["n"] == 0


# ── an album two artists share, when one of them is renamed (CANON-LOWS-1) ──

@pytest.mark.parametrize("there", (True, False), ids=("the name has a row", "it has none"))
@pytest.mark.parametrize("was, by", (("Bob K", _by_merge), ("Bob Kay feat. Cid", _by_split),
                                     ("Bob Kay & Various Artists", _by_cleaning)),
                         ids=("merge", "split", "cleaning"))
def test_an_album_keyed_by_another_artist_keeps_its_id_when_this_one_is_renamed(cur, library, was, by, there):
    """Ann and Bob's "Live" is keyed by Ann, whose shelf listed it; Bob's own
    "Live" is another record. His row takes his right name: the albums his name
    made take the new one's ids, theirs stays theirs with all it holds."""
    import database
    from uuid_utils import album_uuid, artist_uuid

    def artist(name):
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (str(artist_uuid(name)), name))
        return str(artist_uuid(name))

    def album(title, key, *by):
        aid = str(album_uuid(title, key))
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, %s, %s)", (aid, title, str(uuid.uuid4())))
        for a in by:
            cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (aid, a))
        for n in (1, 2):
            tid = str(track_uuid(f"{title} {n}", key))
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s) ON CONFLICT DO NOTHING", (tid, f"{title} {n}"))
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary') "
                        "ON CONFLICT DO NOTHING", (tid, by[0]))
            cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position) VALUES (%s, %s, 1, %s)", (aid, tid, n))
        return aid

    ann, bob = artist("Ann"), artist(was)
    shared = album("Live", "Ann", ann, bob)
    album("Harbour", was, bob)
    if there:
        album("Live", "Bob Kay", artist("Bob Kay"))
    with database.SessionLocal() as db:
        by(db, bob, "Bob Kay")
        db.commit()
    cur.execute("""SELECT al.id::text AS id, al.title, (SELECT count(*) FROM album_tracks s WHERE s.album_id = al.id) AS slots,
                          ARRAY(SELECT ar.name FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id
                                 WHERE aa.album_id = al.id AND aa.role = 'primary' ORDER BY 1) AS by
                     FROM albums al""")
    want = {shared: ("Live", 2, ["Ann", "Bob Kay"]), str(album_uuid("Harbour", "Bob Kay")): ("Harbour", 2, ["Bob Kay"])}
    if there:
        want[str(album_uuid("Live", "Bob Kay"))] = ("Live", 2, ["Bob Kay"])
    assert {r["id"]: (r["title"], r["slots"], r["by"]) for r in cur.fetchall()} == want


@pytest.mark.parametrize("was, by", (("Bob K", _by_merge), ("Bob Kay & Various Artists", _by_cleaning)),
                         ids=("merge", "cleaning"))
def test_a_collaboration_keeps_its_members_when_one_of_them_is_renamed(cur, library, was, by):
    """CANON-LOWS-1 (B-641, S5): "Ann & Bob" was split once and is not split
    again; Bob's row merges into the one his right name has, as does the row of
    a collaboration of his own. Red without it: the duo had Ann alone."""
    import database
    from uuid_utils import artist_uuid
    names = ("Ann", was, "Bob Kay", "Ann & Bob", "Dee")
    for n in names:
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (str(artist_uuid(n)), n))
    for whole, part, role in (("Ann & Bob", "Ann", "primary"), ("Ann & Bob", was, "featured"),
                              (was, "Dee", "primary"), (was, "Bob Kay", "featured"),
                              ("Dee", was, "primary"), ("Dee", "Bob Kay", "featured")):
        cur.execute("INSERT INTO artist_members (compound_artist_id, member_artist_id, role) VALUES (%s, %s, %s)",
                    (str(artist_uuid(whole)), str(artist_uuid(part)), role))
    with database.SessionLocal() as db:
        by(db, str(artist_uuid(was)), "Bob Kay")
        db.commit()
    cur.execute("""SELECT c.name AS whole, p.name AS part, m.role::text AS role FROM artist_members m
                     JOIN artists c ON c.id = m.compound_artist_id JOIN artists p ON p.id = m.member_artist_id""")
    assert {tuple(r.values()) for r in cur.fetchall()} == {
        ("Ann & Bob", "Ann", "primary"), ("Ann & Bob", "Bob Kay", "featured"),
        ("Bob Kay", "Dee", "primary"), ("Dee", "Bob Kay", "featured")}


def test_a_row_the_ai_canon_grouped_is_never_the_groups_phantom(cur, library):
    """An album the AI canon grouped whose copy is gone, its row held by its
    slots: the discography's upsert of the group mints a row of its own and
    links nothing to it, and no re-mint derives its tracklist from the
    group."""
    import discography
    group = str(uuid.uuid4())
    judged, _ = _mint(cur, group)
    cur.execute("UPDATE albums SET mb_match_confidence = 'ai' WHERE id = %s", (judged,))
    cur.execute("SELECT artist_id::text AS a FROM album_artists WHERE album_id = %s", (judged,))
    artist = cur.fetchone()["a"]
    album, inserted = discography._upsert_phantom_album(
        artist, "Hosono Haruomi", {"rg_mbid": group, "title": "Hosono House", "first_year": 1973},
        None, [group])
    assert (album != judged, inserted) == (True, True)
    cur.execute("SELECT count(*) AS n FROM album_artists WHERE album_id = %s", (judged,))
    assert cur.fetchone()["n"] == 1
    assert discography.remint_tracklists(album_ids=[judged])["albums"] == 0


# ── one release group, one row of this node's own (B-519) ────────────────

def _fold():
    """discography.fold_group_rows over every group, as the start-up step
    and the canon's call sites run it: on a session of its own, committed."""
    import database
    import discography
    with database.SessionLocal() as db:
        st = discography.fold_group_rows(db)
        db.commit()
    return st


def _copy(cur, album, folder):
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s)", (album, folder))


def _life(cur) -> dict:
    """What the owner's life and the albums' own data count: never less after
    a fold than before, but the folded rows themselves."""
    cur.execute("""SELECT (SELECT count(*) FROM listening_history) AS listens,
                          (SELECT count(*) FROM listening_sessions WHERE origin_album_id IS NOT NULL) AS sessions,
                          (SELECT count(*) FROM session_tracks WHERE album_id IS NOT NULL) AS session_slots,
                          (SELECT count(*) FROM album_descriptions) AS descriptions,
                          (SELECT count(*) FROM seed_picks) AS picks,
                          (SELECT count(*) FROM albums WHERE user_rating IS NOT NULL) AS ratings,
                          (SELECT count(*) FROM albums WHERE cover_url IS NOT NULL) AS covers,
                          (SELECT count(*) FROM album_variants) AS copies,
                          (SELECT count(DISTINCT genre_id) FROM album_genres) AS genres,
                          (SELECT count(*) FROM albums) AS albums""")
    return dict(cur.fetchone())


def _held_by(cur, album, track):
    """A genre, a description, the owner's rating, a session started from
    `album` with `track` queued from it, and a listen of `track`: what a row
    holds."""
    genre = str(uuid.uuid4())
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, %s)", (genre, "g-" + genre[:8]))
    cur.execute("INSERT INTO album_genres (album_id, genre_id, source, count) VALUES (%s, %s, 'mb', 1)",
                (album, genre))
    cur.execute("INSERT INTO album_descriptions (album_id, source, summary) VALUES (%s, 'wikipedia', 'x')",
                (album,))
    cur.execute("UPDATE albums SET user_rating = 4 WHERE id = %s", (album,))
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id, track_count, ended_at) "
                "VALUES ('album', %s, 1, now()) RETURNING id::text AS id", (album,))
    session = cur.fetchone()["id"]
    cur.execute("INSERT INTO session_tracks (session_id, position, track_id, album_id) VALUES (%s, 1, %s, %s)",
                (session, track, album))
    _listen(cur, track)
    return genre


def test_two_mints_of_one_group_are_one_row_with_all_either_held(cur, library):
    """The phantom layer's restore of 2026-09-01 left the master 18 groups
    held by two phantom rows: the backend's mint, keyed by one member of the
    credit, made between the loss and the restore, and the restored row,
    keyed by another (or under the identity rule of before). The row that
    stands for the group stays — neither has a copy, came from another
    author or is a seed pick, so the lower id — with both artists' links,
    the other's genre, description, rating and sessions; the other's slots
    go (the keeper holds the group's tracklist, B-267 (a)) with their
    tracks, but the one a listen holds (no recording names it one of the
    keeper's). Nothing the owner made is lost, and a second run folds
    nothing."""
    group = str(uuid.uuid4())
    a, a_tracks = _mint(cur, group)
    b, b_tracks = _mint(cur, group, artist_name="Haruomi Hosono", titles=["Hikari", "Kaze", "Umi", "Sora"])
    keeper, folded = sorted([a, b])
    kept, gone = (a_tracks, b_tracks) if keeper == a else (b_tracks, a_tracks)
    genre = _held_by(cur, folded, gone[0])
    before = _life(cur)

    st = _fold()

    assert (st["pairs"], st["slots_dropped"], st["tracks_merged"], st["tracks_removed"]) == (
        1, len(gone), 0, len(gone) - 1)
    assert [r["id"] for r in _group_rows(cur, group)] == [keeper]
    assert [(n, t) for n, t, _ in _slots(cur, keeper)] == list(enumerate(kept, 1))
    assert _exists(cur, gone[0]) and not any(_exists(cur, t) for t in gone[1:])
    cur.execute("SELECT a.name FROM album_artists aa JOIN artists a ON a.id = aa.artist_id "
                "WHERE aa.album_id = %s ORDER BY 1", (keeper,))
    assert [r["name"] for r in cur.fetchall()] == ["Haruomi Hosono", "Hosono Haruomi"]
    cur.execute("""SELECT (SELECT genre_id::text FROM album_genres WHERE album_id = %(k)s) AS genre,
                          (SELECT user_rating FROM albums WHERE id = %(k)s) AS rating,
                          (SELECT origin_album_id::text FROM listening_sessions) AS origin,
                          (SELECT album_id::text FROM session_tracks) AS queued""", {"k": keeper})
    assert dict(cur.fetchone()) == {"genre": genre, "rating": 4, "origin": keeper, "queued": keeper}
    assert _life(cur) == {**before, "albums": before["albums"] - 1}
    assert _fold()["pairs"] == 0


def test_editions_the_owner_holds_stay_apart_and_the_groups_phantom_folds_into_one(cur, library):
    """Two owned rows of one group are two editions — the folder rule's and
    the editions step's — and stay two; the group's phantom, keyed by another
    member, folds into the one that stands for the group (a copy first, then
    the lower id), and its slots go where that row holds a tracklist. Its
    artist's link does not land on the owned album: an owned album's artists
    are its files'."""
    group = str(uuid.uuid4())
    first, _ = _mint(cur, group)
    second, _ = _mint(cur, group, artist_name="Haruomi Hosono", titles=["Hikari (Live)", "Kaze (Live)"])
    phantom, _ = _mint(cur, group, artist_name="細野晴臣")
    _copy(cur, first, "/music/hosono/Hosono House")
    _copy(cur, second, "/music/hosono/Hosono House (Live)")
    st = _fold()
    assert st["pairs"] == 1
    assert {r["id"] for r in _group_rows(cur, group)} == {first, second}
    cur.execute("SELECT aa.album_id::text AS a, ar.name FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id "
                "ORDER BY ar.name")
    assert [(r["a"], r["name"]) for r in cur.fetchall()] == [(second, "Haruomi Hosono"), (first, "Hosono Haruomi")]
    assert _fold()["pairs"] == 0


def test_an_owned_album_with_no_tracklist_takes_the_phantoms_and_its_own_cover_stays(cur, library):
    """An owned album bound to the group with no slots of its own takes the
    phantom's tracklist (the state of a rip that landed on its phantom's id),
    whichever id is the lower — the row with a copy stands for the group —,
    and keeps its own group and confidence; the phantom's Cover Art Archive
    front comes along only where no file of the album carries art (the page
    prefers the url over the file's)."""
    for art in (False, True):
        group = str(uuid.uuid4())
        owned, owned_tracks = _mint(cur, group, artist_name=f"Owner {art}", titles=["One"])
        phantom, phantom_tracks = _mint(cur, group, artist_name=f"Member {art}")
        cur.execute("DELETE FROM album_tracks WHERE album_id = %s", (owned,))
        cur.execute("UPDATE albums SET mb_match_confidence = 'overlap_verified' WHERE id = %s", (owned,))
        cur.execute("UPDATE albums SET cover_url = 'https://example.invalid/front' WHERE id = %s", (phantom,))
        _copy(cur, owned, f"/music/owner-{art}")
        if art:
            cover = str(uuid.uuid4())
            cur.execute("""INSERT INTO covers (id, content_hash, source_type, source_path, width, height,
                                               data, bytes)
                           VALUES (%s, sha256(convert_to(%s, 'UTF8')), 'embedded', %s, 1, 1, '', 0)""",
                        (cover, cover, f"flac:/music/owner-{art}/01.flac#0"))
            cur.execute("""INSERT INTO media_files (track_id, file_path, album_variant_id, cover_id)
                           SELECT %s, %s, av.id, %s FROM album_variants av WHERE av.album_id = %s""",
                        (owned_tracks[0], f"/music/owner-{art}/01.flac", cover, owned))
        assert _fold()["pairs"] == 1
        assert [r["id"] for r in _group_rows(cur, group)] == [owned]
        assert [(n, t) for n, t, _ in _slots(cur, owned)] == list(enumerate(phantom_tracks, 1))
        cur.execute("SELECT musicbrainz_id::text AS g, mb_match_confidence::text AS c, cover_url "
                    "FROM albums WHERE id = %s", (owned,))
        assert dict(cur.fetchone()) == {"g": group, "c": "overlap_verified",
                                        "cover_url": None if art else "https://example.invalid/front"}


def test_a_row_another_author_gave_or_the_ai_canon_grouped_is_never_folded(cur, library, scratch_dsn):
    """A seed's or a share's row beside an owned album of its group stays —
    its group is its author's word —, while this node's own mint of the group
    folds into the owned album; and a row the AI canon grouped is none of the
    group's: a phantom beside it stays, and it folds into nothing."""
    group = str(uuid.uuid4())
    owned, _ = _mint(cur, group)
    _copy(cur, owned, "/music/hosono")
    seed, _, structural = _structural(group)
    _insert(scratch_dsn, structural)
    mint, _ = _mint(cur, group, artist_name="Haruomi Hosono")
    judged_group = str(uuid.uuid4())
    judged, _ = _mint(cur, judged_group, artist_name="Judged")
    _copy(cur, judged, "/music/judged")
    cur.execute("UPDATE albums SET mb_match_confidence = 'ai' WHERE id = %s", (judged,))
    beside, _ = _mint(cur, judged_group, artist_name="Beside")
    assert _fold()["pairs"] == 1
    assert {r["id"] for r in _group_rows(cur, group)} == {owned, seed}
    assert {r["id"] for r in _group_rows(cur, judged_group)} == {judged, beside}
    cur.execute("SELECT 1 FROM albums WHERE id = %s", (mint,))
    assert cur.fetchone() is None


@pytest.mark.parametrize("fed", ("a dump", "slices"))
def test_the_start_folds_the_groups_rows_standing_once(cur, library, monkeypatch, fed):
    """group_rows_v1 on the master's two kinds of pairs: an owned album the
    canon bound to its group beside the group's phantom of another key
    ("New Age of Earth": the copy's album keyed by Ashra, the phantom by Ash
    Ra Tempel, its slots on the copy's tracks, a listen on them), and two
    phantoms of one group the restore of 2026-09-01 left, their tracks
    shared, one keyed under the identity rule of before ("Soul Love"). One
    row a group, every listen where it was; a second start folds nothing. On
    a node fed by slices the owned album's group is the editions step's to
    confirm first: that pair stays, its artist due again."""
    import db_migrate
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: fed == "slices")
    owned_group, restored = str(uuid.uuid4()), str(uuid.uuid4())
    owned, owned_tracks = _mint(cur, owned_group, artist_name="Ashra")
    phantom, _ = _mint(cur, owned_group, artist_name="Ash Ra Tempel")
    cur.execute("DELETE FROM album_tracks WHERE album_id = %s", (owned,))
    cur.execute("UPDATE album_tracks SET track_id = t.o FROM (SELECT unnest(%s::uuid[]) AS o, "
                "generate_series(1, %s) AS n) t WHERE album_id = %s AND position = t.n",
                (owned_tracks, len(owned_tracks), phantom))
    cur.execute("UPDATE albums SET mb_match_confidence = 'positional' WHERE id = %s", (owned,))
    _copy(cur, owned, "/music/ashra/New Age of Earth")
    _listen(cur, owned_tracks[0])
    first, shared = _mint(cur, restored, artist_name="Aaron Neville")
    # the restored row keyed under the identity rule of before (v1)
    second = str(uuid.uuid5(NAMESPACE, f"album:{normalize_key('Percy Sledge')}:{normalize_key('Soul Love')}"))
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Soul Love', %s)", (second, restored))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) "
                "SELECT %s, artist_id, role FROM album_artists WHERE album_id = %s", (second, first))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position) "
                "SELECT %s, track_id, disc, position FROM album_tracks WHERE album_id = %s", (second, first))
    _listen(cur, shared[1])
    cur.execute("UPDATE artists SET last_mb_sync = now()")
    before = _life(cur)

    st = db_migrate._fold_group_rows()

    folds_owned = fed == "a dump"
    assert (st["pairs"], st["woken"]) == ((2, 0) if folds_owned else (1, 1))
    assert [r["id"] for r in _group_rows(cur, owned_group)] == ([owned] if folds_owned else sorted([owned, phantom]))
    if folds_owned:
        assert [(n, t) for n, t, _ in _slots(cur, owned)] == list(enumerate(owned_tracks, 1))
    cur.execute("SELECT name FROM artists WHERE last_mb_sync IS NULL")
    assert [r["name"] for r in cur.fetchall()] == ([] if folds_owned else ["Ashra"])
    assert [r["id"] for r in _group_rows(cur, restored)] == [min(first, second)]
    assert [(n, t) for n, t, _ in _slots(cur, min(first, second))] == list(enumerate(shared, 1))
    assert _life(cur) == {**before, "albums": before["albums"] - st["pairs"]}
    assert db_migrate._fold_group_rows()["pairs"] == 0


@pytest.mark.parametrize("keeper_is", ("a phantom", "an owned album"))
def test_a_slot_of_a_recording_the_keeper_holds_brings_its_track_along(cur, library, keeper_is):
    """Two rows of one group whose slots name the same recordings on
    different tracks (one minted under another spelling of its artist, or
    under the identity rule of before) — the keeper a phantom, or an owned
    album holding MusicBrainz's slots on its files' tracks: the folded row's
    slots are dropped — the keeper holds the tracklist —, but a track its
    slot alone held merges into the keeper's slot of the same recording,
    with the listen the owner gave it; nothing lands on a track no album
    holds, and the keeper's tracks keep their own primary artist (a file's
    is the file's and MusicBrainz's alone)."""
    group = str(uuid.uuid4())
    a, a_tracks = _mint(cur, group)
    b, b_tracks = _mint(cur, group, artist_name="Haruomi Hosono")
    recs = [str(uuid.uuid4()) for _ in TITLES]
    for album in (a, b):
        for n, rec in enumerate(recs, 1):
            cur.execute("UPDATE album_tracks SET recording_mbid = %s WHERE album_id = %s AND position = %s",
                        (rec, album, n))
    if keeper_is == "an owned album":
        _copy(cur, a, "/music/hosono/Hosono House")
        for n, t in enumerate(a_tracks, 1):
            cur.execute("""INSERT INTO media_files (track_id, file_path, album_variant_id)
                           SELECT %s, %s, id FROM album_variants WHERE album_id = %s""",
                        (t, f"/music/hosono/Hosono House/{n:02d}.flac", a))
        keeper, folded = a, b
    else:
        keeper, folded = sorted([a, b])
    kept, gone = (a_tracks, b_tracks) if keeper == a else (b_tracks, a_tracks)
    head = "Hosono Haruomi" if keeper == a else "Haruomi Hosono"
    _listen(cur, gone[1])
    before = _life(cur)
    st = _fold()
    assert (st["pairs"], st["slots_dropped"], st["tracks_merged"]) == (1, len(TITLES), len(TITLES))
    assert [r["id"] for r in _group_rows(cur, group)] == [keeper]
    assert [(n, t) for n, t, _ in _slots(cur, keeper)] == list(enumerate(kept, 1))
    assert not any(_exists(cur, t) for t in gone)
    cur.execute("SELECT track_id::text AS t FROM listening_history")
    assert [r["t"] for r in cur.fetchall()] == [kept[1]]
    cur.execute("""SELECT ta.track_id::text AS t, array_agg(ar.name ORDER BY ar.name) AS names
                     FROM track_artists ta JOIN artists ar ON ar.id = ta.artist_id
                    WHERE ta.role = 'primary' GROUP BY 1""")
    assert {r["t"]: r["names"] for r in cur.fetchall()} == {t: [head] for t in kept}
    assert _life(cur) == {**before, "albums": before["albums"] - 1}


def test_a_seed_pick_is_never_folded_and_stands_for_its_group(cur, library):
    """The master's seed export finds a pick by its id: a pick row is never
    folded. Beside another phantom of its group the pick stands for the group
    whatever the ids, and the other folds into it; beside an owned album of
    its group it stays a row of its own."""
    lone, owned_group = str(uuid.uuid4()), str(uuid.uuid4())
    a, _ = _mint(cur, lone)
    b, _ = _mint(cur, lone, artist_name="Haruomi Hosono")
    pick = max(a, b)
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (pick,))
    owned, _ = _mint(cur, owned_group, artist_name="Ashra")
    _copy(cur, owned, "/music/ashra/New Age of Earth")
    owned_pick, _ = _mint(cur, owned_group, artist_name="Ash Ra Tempel")
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 2)", (owned_pick,))
    assert _fold()["pairs"] == 1
    assert [r["id"] for r in _group_rows(cur, lone)] == [pick]
    assert {r["id"] for r in _group_rows(cur, owned_group)} == {owned, owned_pick}
    cur.execute("SELECT album_id::text AS a FROM seed_picks ORDER BY rank")
    assert [r["a"] for r in cur.fetchall()] == [pick, owned_pick]
    assert _fold()["pairs"] == 0


def test_an_owned_album_holding_its_tracklist_drops_the_phantoms_slots(cur, library):
    """B-267 (a)'s slot rule in a fold into an owned album: where the keeper
    holds a tracklist (MusicBrainz's, on its copy's tracks), the phantom's
    slots — maybe another release of the group — are dropped, never moved
    into places the keeper's release lacks; its tracks nothing refers to go,
    the one the owner heard stays."""
    group = str(uuid.uuid4())
    owned, owned_tracks = _mint(cur, group, artist_name="Ashra")
    _copy(cur, owned, "/music/ashra/New Age of Earth")
    phantom, phantom_tracks = _mint(cur, group, artist_name="Ash Ra Tempel",
                                    titles=["Sunrain", "Ocean of Tenderness", "Deep Distance", "Nightdust"])
    _listen(cur, phantom_tracks[3])
    st = _fold()
    assert (st["pairs"], st["slots_dropped"], st["tracks_removed"]) == (1, 4, 3)
    assert [(n, t) for n, t, _ in _slots(cur, owned)] == list(enumerate(owned_tracks, 1))
    assert [_exists(cur, t) for t in phantom_tracks] == [False, False, False, True]
    assert [r["id"] for r in _group_rows(cur, group)] == [owned]
