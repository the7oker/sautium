"""A copy's removal takes its album and tracks, and leaves MusicBrainz's
tracklists as they were (PI-NODE-2D item 5, F21; CARRY-BY-ID-1).

A removed copy once left its album and tracks behind as a phantom built from
the person's tags (436 albums and 4 161 tracks with no file on a box after
"Remove albums that are away"): the signing pass wrote the copy's tags into
`album_tracks`. Since 2026-12-08 (CARRY-BY-ID-1, delta 093) the table holds
MusicBrainz's tracklists alone: a copy writes no row, so its removal — the
scanner's, the CUE supersede's, an HQPlayer library's forget — leaves an
album held by nothing, which goes; an album MusicBrainz wrote, or one the
seed picked, stays.

On a real PostgreSQL — the module's scratch database (conftest.scratch_dsn),
the pool and the SQLAlchemy sessions pointed at it. Skipped where there is no
cluster.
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

import psycopg2.extras  # noqa: E402
import psycopg2.pool  # noqa: E402

import scanner  # noqa: E402
from tests import conftest  # noqa: E402

MIGRATIONS = REPO / "desktop" / "migrations"
DELTA = next(MIGRATIONS.glob("*_tracklists_musicbrainz_only.sql"))


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A music folder that answers and holds none of the catalogued files:
    every seeded file is missing, the folder itself is there."""
    from config import settings
    root = tmp_path / "music"
    (root / "Elsewhere").mkdir(parents=True)
    monkeypatch.setattr(settings, "music_library_path", str(root))
    monkeypatch.setattr(settings, "music_host_path", (tmp_path / "host" / "Music").as_posix())
    monkeypatch.setattr(scanner, "folder_unreachable", lambda path, wake=True: False)
    return settings.music_host_path


@pytest.fixture
def cur(scratch_dsn, monkeypatch, library):
    import database
    import db_pool
    from sqlalchemy.orm import sessionmaker
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
        c.execute("TRUNCATE listening_history, tracks, albums, artists, genres, hqp_endpoints CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


def _file(root, artist, album, number, title, folder=None, seconds=200.0):
    """What extract_metadata hands the import for one file of a rip."""
    return (f"{root}/{folder or album}",
            {"file_path": f"{root}/{folder or album}/{number:02d}. {title}.flac",
             "title": title, "artist": artist, "album_artist": artist, "album": album,
             "track_number": number, "disc_number": 1, "duration_seconds": seconds,
             "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16})


def _scan(root, artist, album, titles, folder=None):
    """A copy scanned: the scanner's own import."""
    scanner.import_metadata([_file(root, artist, album, n, t, folder) for n, t in enumerate(titles, 1)],
                            sink=scanner.LOCAL_FILES, stats={})


def _mint(cur, album_title):
    """MusicBrainz's tracklist of the album, one slot per file of its copy, as
    the mint writes it."""
    cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms)
                   SELECT DISTINCT av.album_id, mf.track_id, 1, mf.track_number, 200000
                     FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                     JOIN albums al ON al.id = av.album_id WHERE al.title = %s""", (album_title,))


def _album(cur, title):
    cur.execute("SELECT id::text AS id FROM albums WHERE title = %s", (title,))
    return cur.fetchone()["id"]


def _slots(cur, album_title=None):
    cur.execute("""SELECT al.title AS album, t.title AS track, at.position
                     FROM album_tracks at JOIN albums al ON al.id = at.album_id
                     JOIN tracks t ON t.id = at.track_id
                    WHERE %(a)s::text IS NULL OR al.title = %(a)s
                    ORDER BY al.title, at.disc, at.position""", {"a": album_title})
    return [(r["album"], r["track"], r["position"]) for r in cur.fetchall()]


def _titles(cur, table):
    cur.execute(f"SELECT {'name' if table == 'artists' else 'title'} AS t FROM {table} ORDER BY 1")
    return [r["t"] for r in cur.fetchall()]


def _away(cur, album_title):
    cur.execute("""UPDATE album_variants av SET absent_since = now() FROM albums al
                    WHERE al.id = av.album_id AND al.title = %s""", (album_title,))


def _remove_away():
    """The Away row's removal: the plan (rolled back), then the yes held to
    the plan's counts. Returns (the plan's counts, the removal's)."""
    plan = scanner.plan_away_removal()
    asked = scanner.prune_counts(plan)
    done = scanner.prune_missing_files(plan["file_ids"], asked)
    assert not done.get("grew")
    return asked, scanner.prune_counts(done)


def test_a_copy_writes_no_slot_and_its_removal_takes_its_album_and_tracks(cur, library):
    """The box's case: a copy scanned, set away and removed. Its album held
    nothing but the copy, and goes with it."""
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    assert _slots(cur) == []

    _away(cur, "Movements")
    asked, removed = _remove_away()

    assert (_titles(cur, "albums"), _titles(cur, "tracks"), _slots(cur)) == ([], [], [])
    assert _titles(cur, "artists") == []
    # the question named what the yes removed
    assert asked == removed
    assert (asked["files"], asked["copies"], asked["tracks"], asked["albums"], asked["artists"]) == (
        2, 0, 2, 1, 1)


def test_a_track_that_was_heard_stays_and_its_album_goes(cur, library):
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    cur.execute("""INSERT INTO listening_history (track_id, started_at, duration_listened, completed)
                   SELECT id, now(), 200, TRUE FROM tracks WHERE title = 'Sol'""")

    _away(cur, "Movements")
    asked, removed = _remove_away()

    assert (_titles(cur, "albums"), _titles(cur, "tracks"), _slots(cur)) == ([], ["Sol"], [])
    assert asked == removed and (asked["tracks"], asked["albums"]) == (1, 1)
    assert _titles(cur, "artists") == ["Solar Fields"]      # the heard track's credit


def test_an_album_musicbrainz_wrote_stays_a_phantom_when_its_copy_goes(cur, library):
    """The copy that came and went leaves the album as MusicBrainz wrote it."""
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    _mint(cur, "Movements")

    _away(cur, "Movements")
    asked, removed = _remove_away()

    assert _titles(cur, "albums") == ["Movements"]
    assert _slots(cur) == [("Movements", "Sol", 1), ("Movements", "Circles of Motion", 2)]
    assert _titles(cur, "tracks") == ["Circles of Motion", "Sol"]
    cur.execute("SELECT count(*) AS n FROM album_variants")
    assert cur.fetchone()["n"] == 0
    # the copy went, the music it was a copy of stays: asked about as a copy
    assert asked == removed and (asked["copies"], asked["tracks"], asked["albums"]) == (1, 0, 0)


def test_one_copy_of_two_removed_takes_nothing_of_the_album(cur, library):
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"], folder="Movements [24-96]")

    cur.execute("UPDATE album_variants SET absent_since = now() WHERE directory_path LIKE '%%24-96]'")
    asked, removed = _remove_away()

    assert _slots(cur) == []
    assert (_titles(cur, "albums"), _titles(cur, "tracks")) == (["Movements"], ["Circles of Motion", "Sol"])
    assert asked == removed and (asked["copies"], asked["tracks"], asked["albums"]) == (1, 0, 0)



def test_a_removal_names_its_files_a_part_at_a_time_and_plans_as_one_statement_would(cur, library,
                                                                                     monkeypatch):
    """The removal names its set db_pool.ID_BATCH ids a statement —
    PostgreSQL plans an id array element by element (MEM-BOUND-1, B-373) —
    and each statement runs over every part before the next: the plan one
    id a part asks what one statement over the whole set asks, and the yes
    removes that, the copy of an album that stays, the album that goes with
    its only copy, its artist, and the track a listen keeps."""
    import db_pool
    from tests.test_hqp_library import _Arrays
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"], folder="Movements [24-96]")
    _scan(library, "Carbon Based Lifeforms", "Hydroponic Garden", ["Central Plains", "Tensor", "Vortex"])
    cur.execute("""INSERT INTO listening_history (track_id, started_at, duration_listened, completed)
                   SELECT id, now(), 200, TRUE FROM tracks WHERE title = 'Tensor'""")
    cur.execute("""UPDATE album_variants SET absent_since = now()
                    WHERE directory_path NOT LIKE '%%24-96]'""")
    plans = []
    for batch in (10 ** 9, 1):
        monkeypatch.setattr(db_pool, "ID_BATCH", batch)
        plans.append(scanner.plan_away_removal())
    whole, parted = plans
    assert parted == whole
    asked = scanner.prune_counts(whole)
    assert (asked["files"], asked["copies"], asked["tracks"], asked["albums"], asked["artists"]) == (
        3, 1, 2, 1, 0)
    cur.execute("SELECT id::text AS id FROM tracks")
    tracks = [r["id"] for r in cur.fetchall()]
    with _Arrays() as sent:
        done = scanner.prune_missing_files(whole["file_ids"], asked)
    assert not done.get("grew") and scanner.prune_counts(done) == asked
    assert sent.most(whole["file_ids"]) == 1 and sent.most(tracks) == 1
    assert (_titles(cur, "albums"), _titles(cur, "tracks")) == (
        ["Movements"], ["Circles of Motion", "Sol", "Tensor"])
    assert _titles(cur, "artists") == ["Carbon Based Lifeforms", "Solar Fields"]

def _pick(cur, album_title, rank=1):
    """The seed picked the album: its row in seed_picks, as the seed's import leaves it."""
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) SELECT id, 1, %s FROM albums WHERE title = %s",
                (rank, album_title))


def _picks(cur):
    cur.execute("SELECT al.title AS t FROM seed_picks sp JOIN albums al ON al.id = sp.album_id ORDER BY 1")
    return [r["t"] for r in cur.fetchall()]


def test_a_picks_copy_goes_and_the_album_keeps_its_tracklist_and_the_pick(cur, library):
    """On the node that builds the seed the picks are its own albums, their
    tracklists MusicBrainz's. The owner removes a pick's copy: every other
    deleter spares a pick, and so does the removal — the album stays, still
    the seed's to export; the question says a copy. The album beside it goes
    as any does."""
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    _scan(library, "Carbon Based Lifeforms", "Hydroponic Garden", ["Central Plains", "Tensor"])
    _mint(cur, "Movements")
    _pick(cur, "Movements")

    cur.execute("UPDATE album_variants SET absent_since = now()")
    asked, removed = _remove_away()

    assert _titles(cur, "albums") == ["Movements"] and _picks(cur) == ["Movements"]
    assert _slots(cur) == [("Movements", "Sol", 1), ("Movements", "Circles of Motion", 2)]
    assert _titles(cur, "tracks") == ["Circles of Motion", "Sol"]
    cur.execute("SELECT count(*) AS n FROM album_variants")
    assert cur.fetchone()["n"] == 0
    # the pick's copy went and its album stays: a copy; the other album: music
    assert asked == removed
    assert (asked["files"], asked["copies"], asked["tracks"], asked["albums"], asked["artists"]) == (
        2, 1, 2, 1, 1)


def test_a_pick_the_seed_brought_keeps_its_rows_when_a_rip_of_it_comes_and_goes(cur, library):
    """The receiving side: the pick's album and slots are the seed's
    (`imported`), never the removal's; a rip's bonus track writes no slot and
    goes with the rip."""
    import seed_import
    from uuid_utils import album_uuid, track_uuid
    album = str(album_uuid("Movements", "Solar Fields"))
    tracks = [str(track_uuid(t, "Solar Fields")) for t in ("Sol", "Circles of Motion")]
    seed_import.insert_structural(cur.connection, {
        "albums": [{"id": album, "title": "Movements", "musicbrainz_id": str(uuid.uuid4())}],
        "tracks": [{"id": t, "title": title} for t, title in zip(tracks, ("Sol", "Circles of Motion"))],
        "album_tracks": [{"album_id": album, "track_id": t, "disc": 1, "position": n, "length_ms": 200000}
                         for n, t in enumerate(tracks, 1)],
        "seed_picks": [{"album_id": album, "tier": 1, "rank": 1}]})
    cur.execute("SELECT DISTINCT imported FROM album_tracks")
    assert [r["imported"] for r in cur.fetchall()] == [True]

    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion", "A Bonus"])
    _away(cur, "Movements")
    asked, removed = _remove_away()

    assert _titles(cur, "albums") == ["Movements"] and _picks(cur) == ["Movements"]
    assert _slots(cur) == [("Movements", "Sol", 1), ("Movements", "Circles of Motion", 2)]
    assert _titles(cur, "tracks") == ["Circles of Motion", "Sol"]
    assert asked == removed and (asked["copies"], asked["tracks"], asked["albums"]) == (1, 1, 0)


def _hqp_copies(cur):
    """An HQPlayer's copy of every album, file for file; returns its files' ids."""
    cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
    endpoint = cur.fetchone()["id"]
    cur.execute("""INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id)
                   SELECT id, '/smb/' || title, 'hqplayer', %s FROM albums""", (endpoint,))
    cur.execute("""INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path, track_number)
                   SELECT mf.track_id, hv.id, hv.directory_path || '/' || mf.track_number, mf.track_number
                     FROM media_files mf JOIN album_variants lv ON lv.id = mf.album_variant_id
                     JOIN album_variants hv ON hv.album_id = lv.album_id AND hv.location = 'hqplayer'
                   RETURNING id""")
    return [r["id"] for r in cur.fetchall()]


def test_a_forgotten_hqplayer_copy_leaves_a_pick_its_album(cur, library):
    """The forget is a removal as the scanner's is: the pick's album stays
    behind its last copy, the album beside it goes."""
    import hqp_library
    from database import get_db_context
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    _scan(library, "Carbon Based Lifeforms", "Hydroponic Garden", ["Central Plains", "Tensor"])
    _mint(cur, "Movements")
    _pick(cur, "Movements")
    held = _hqp_copies(cur)
    cur.execute("UPDATE album_variants SET absent_since = now() WHERE location = 'local'")
    _remove_away()

    with get_db_context() as db:
        stats = hqp_library._forget(db, held)
        db.commit()

    assert (stats["orphan_variants"], stats["orphan_albums"], stats["orphan_tracks"]) == (2, 1, 2)
    assert _titles(cur, "albums") == ["Movements"] and _picks(cur) == ["Movements"]
    assert _slots(cur) == [("Movements", "Sol", 1), ("Movements", "Circles of Motion", 2)]


# B-151: a pick owned before the seed and never given a tracklist went with
# its copy, its seed_picks row with it by the cascade: the one road that did
# not spare a pick. The album beside it, held by nothing, goes as before.

def test_a_pick_with_no_slot_at_all_stays_when_its_copy_is_removed(cur, library):
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    _scan(library, "Carbon Based Lifeforms", "Hydroponic Garden", ["Central Plains", "Tensor"])
    _pick(cur, "Movements")
    assert _slots(cur) == []

    cur.execute("UPDATE album_variants SET absent_since = now()")
    asked, removed = _remove_away()

    assert _titles(cur, "albums") == ["Movements"] and _picks(cur) == ["Movements"]
    assert asked == removed and (asked["copies"], asked["albums"]) == (1, 1)


def test_a_forgotten_hqplayer_copy_leaves_a_pick_with_no_slot_its_album(cur, library):
    import hqp_library
    from database import get_db_context
    _scan(library, "Solar Fields", "Movements", ["Sol", "Circles of Motion"])
    _scan(library, "Carbon Based Lifeforms", "Hydroponic Garden", ["Central Plains", "Tensor"])
    _pick(cur, "Movements")
    held = _hqp_copies(cur)
    cur.execute("UPDATE album_variants SET absent_since = now() WHERE location = 'local'")
    _remove_away()
    assert _slots(cur) == []

    with get_db_context() as db:
        stats = hqp_library._forget(db, held)
        db.commit()

    assert (stats["orphan_variants"], stats["orphan_albums"]) == (2, 1)
    assert _titles(cur, "albums") == ["Movements"] and _picks(cur) == ["Movements"]


# The delta. A node before it: 001's schema with the album layer's seals and
# album_tracks.source put back as 075 and the seal guards made them.
_BEFORE_093 = """
ALTER TABLE albums ADD COLUMN author_pubkey CHAR(64), ADD COLUMN signature CHAR(128),
    ADD COLUMN batch_root CHAR(64) REFERENCES signing_batches(batch_root), ADD COLUMN merkle_proof JSONB;
ALTER TABLE album_tracks ADD COLUMN author_pubkey CHAR(64), ADD COLUMN signature CHAR(128),
    ADD COLUMN batch_root CHAR(64) REFERENCES signing_batches(batch_root), ADD COLUMN merkle_proof JSONB;
CREATE INDEX idx_albums_unsigned ON albums (id) WHERE signature IS NULL;
CREATE INDEX idx_albums_unstamped ON albums (id) INCLUDE (signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE INDEX idx_album_tracks_unsigned ON album_tracks (track_id) WHERE signature IS NULL;
CREATE INDEX idx_album_tracks_unstamped ON album_tracks (id) INCLUDE (signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE FUNCTION seal_guard_albums() RETURNS trigger AS $$ BEGIN RETURN NEW; END $$ LANGUAGE plpgsql;
CREATE FUNCTION seal_guard_album_tracks() RETURNS trigger AS $$ BEGIN RETURN NEW; END $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_albums_seal_guard BEFORE UPDATE ON albums
    FOR EACH ROW EXECUTE FUNCTION seal_guard_albums();
CREATE TRIGGER trg_album_tracks_seal_guard BEFORE UPDATE ON album_tracks
    FOR EACH ROW EXECUTE FUNCTION seal_guard_album_tracks();
"""


def _objects(conn):
    """The catalogue's own text of what the delta touches."""
    with conn.cursor() as c:
        c.execute("""SELECT table_name, column_name, udt_name, is_nullable, column_default
                       FROM information_schema.columns
                      WHERE table_schema = 'public' AND table_name IN ('albums', 'album_tracks')
                      ORDER BY 1, 2""")
        columns = c.fetchall()
        c.execute("SELECT typname FROM pg_type WHERE typname = 'tracklist_source'")
        types = c.fetchall()
        c.execute("""SELECT indexname, indexdef FROM pg_indexes
                      WHERE schemaname = 'public' AND tablename IN ('albums', 'album_tracks') ORDER BY 1""")
        indexes = c.fetchall()
        c.execute("""SELECT tgname FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid
                      WHERE r.relname IN ('albums', 'album_tracks') AND NOT t.tgisinternal ORDER BY 1""")
        triggers = c.fetchall()
        c.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'seal_guard_album%%' ORDER BY 1")
        return {"columns": columns, "types": types, "indexes": indexes, "triggers": triggers,
                "functions": c.fetchall()}


def _delta_rows(c):
    """A node before the delta: a copy's tag rows beside MusicBrainz's, a
    pick with a copy, a pick without one, a phantom. Returns the ids."""
    cur = c.cursor()
    ids = {k: str(uuid.uuid4()) for k in ("owned", "pick", "bare_pick", "phantom", "artist", "other",
                                          "t1", "t2", "t3", "t4")}
    cur.execute("INSERT INTO artists (id, name, last_album_sync) VALUES (%s, 'Picked', now()), "
                "(%s, 'Other', now())", (ids["artist"], ids["other"]))
    for t in ("t1", "t2", "t3", "t4"):
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (ids[t], t))
    for a in ("owned", "pick", "bare_pick", "phantom"):
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (ids[a], a))
    for a in ("owned", "pick"):
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s)", (ids[a], f"/m/{a}"))
    for rank, a in enumerate(("pick", "bare_pick"), 1):
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, %s)", (ids[a], rank))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary'), "
                "(%s, %s, 'primary')", (ids["pick"], ids["artist"], ids["bare_pick"], ids["other"]))
    rows = [("owned", "t1", 1, "tag"), ("owned", "t2", 2, "mb"), ("pick", "t3", 1, "tag"),
            ("bare_pick", "t4", 1, "tag"), ("phantom", "t4", 1, "mb")]
    for a, t, pos, src in rows:
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position, source)
                       VALUES (%s, %s, 1, %s, %s::tracklist_source)""", (ids[a], ids[t], pos, src))
    return ids


def test_the_delta_takes_a_copys_tag_rows_and_makes_the_baselines_schema(scratch_dsn):
    """001 alone, a node from before the delta brought up by it, and 001 with
    every delta hold the same objects; the delta again is a no-op. On the way
    it deletes the tag rows of the albums with a copy and makes a copied
    pick's artists due for their discography run."""
    name = "sautium_test_tracklists_musicbrainz_only"
    assert conftest._recreate(name, create=True)
    try:
        c = psycopg2.connect(dbname=name, **conftest.PG)
        c.autocommit = True
        with c.cursor() as cur:
            cur.execute((MIGRATIONS / "001_initial.sql").read_text(encoding="utf-8"))
            alone = _objects(c)
            cur.execute(_BEFORE_093)
            cur.execute((MIGRATIONS / "075_tracklist_source.sql").read_text(encoding="utf-8"))
            ids = _delta_rows(c)
            for _ in range(2):
                cur.execute(DELTA.read_text(encoding="utf-8"))
                assert _objects(c) == alone
            name_of = {v: k for k, v in ids.items()}
            cur.execute("SELECT album_id::text, track_id::text FROM album_tracks")
            assert sorted((name_of[a], name_of[t]) for a, t in cur.fetchall()) == [
                ("bare_pick", "t4"), ("owned", "t2"), ("phantom", "t4")]
            cur.execute("SELECT name, last_album_sync IS NULL FROM artists ORDER BY 1")
            assert cur.fetchall() == [("Other", False), ("Picked", True)]
        c.close()
    finally:
        conftest._recreate(name, create=False)
    c = psycopg2.connect(scratch_dsn)
    try:
        assert _objects(c) == alone
    finally:
        c.close()
    assert not any(col[1] in ("source", "signature", "author_pubkey", "batch_root", "merkle_proof")
                   for col in alone["columns"])
    assert alone["types"] == [] and alone["functions"] == []
