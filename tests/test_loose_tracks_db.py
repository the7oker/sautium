"""An artist's loose tracks form one album (SINGLES-1, B-400), on a real
PostgreSQL built from the migrations, from real FLAC files a scan reads
(test_library_reread_db's fixtures): the folder rule makes one album of an
artist's loose folders, each folder one copy; an album the files number,
a folder named like a release and a pile that names no artist stay; the data
step (loose_tracks_v1) moves what the rule makes loose, once, and no track
id; the id follows an artist's rename and survives a re-normalisation; the
canon's last word — a copy the cascade binds to one release leaves the loose
tracks, under its folder's name, and stays out; an AI-tier group keeps no
copy out; a later bind lifts — an import and a lift of one folder never
overlap (the folder stripes), and a share carries the kind. Skipped
without a cluster or ffmpeg."""

import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("mutagen.flac")

import scanner  # noqa: E402
from album_identity import LOOSE, LOOSE_NAME, VARIOUS_ARTISTS  # noqa: E402
from tests.test_library_reread_db import _clean, _flac, _scan, _tag, pytestmark, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from uuid_utils import album_uuid, artist_uuid, loose_album_uuid  # noqa: E402

ARTIST_MBID = "51e60000-0000-4000-8000-000000000001"
RG = "51e60000-0000-4000-8000-0000000000a1"


def _copies(cur):
    """{directory leaf path: (album id, album title, loose, group, confidence, raw title, raw artist)}."""
    cur.execute("""SELECT av.directory_path, al.id::text, al.title, al.loose, al.musicbrainz_id::text,
                          al.mb_match_confidence::text, av.raw_title, av.raw_artist
                     FROM album_variants av JOIN albums al ON al.id = av.album_id
                    WHERE EXISTS (SELECT 1 FROM media_files mf WHERE mf.album_variant_id = av.id)""")
    return {"/".join(r[0].split("/")[-2:]): r[1:] for r in cur.fetchall()}


def _track_ids(cur):
    cur.execute("SELECT mf.file_path, mf.track_id::text, t.occurrence FROM media_files mf "
                "JOIN tracks t ON t.id = mf.track_id ORDER BY mf.file_path")
    return cur.fetchall()


def _aero_chord(template, library):
    """An artist's folder of loose files and its [TR24] folder of more."""
    for name in ("Surface", "Boundless"):
        _flac(template, library / "Aero Chord" / f"{name}.flac", name, "Aero Chord")
    for name in ("Ghost", "Shadows"):
        _flac(template, library / "Aero Chord" / "[TR24]" / f"{name}.flac", name, "Aero Chord")


def _old_rule(monkeypatch):
    """The folder rule before SINGLES-1: no group is nominated."""
    real = scanner.assign_dir_albums
    monkeypatch.setattr(scanner, "assign_dir_albums",
                        lambda d, files, bound=None, nominate=True: real(d, files, bound, nominate=False))
    return real


def test_an_artist_folder_and_its_bracketed_folder_are_one_album_of_two_copies(cur, library, template):
    _clean(cur)
    _aero_chord(template, library)
    assert _scan()["added"] == 4
    bucket = str(loose_album_uuid("Aero Chord"))
    copies = _copies(cur)
    assert copies == {
        "Music/Aero Chord": (bucket, LOOSE_NAME, True, None, None, LOOSE, "Aero Chord"),
        "Aero Chord/[TR24]": (bucket, LOOSE_NAME, True, None, None, LOOSE, "Aero Chord"),
    }
    cur.execute("SELECT release_year, title_latin FROM albums WHERE id = %s", (bucket,))
    assert cur.fetchone() == (None, "other tracks")
    cur.execute("SELECT artist_id::text FROM album_artists WHERE album_id = %s AND role = 'primary'", (bucket,))
    assert cur.fetchall() == [(str(artist_uuid("Aero Chord")),)]
    # a third loose file read later joins the copy its folder holds
    _flac(template, library / "Aero Chord" / "Ascend.flac", "Ascend", "Aero Chord")
    assert _scan()["added"] == 1
    assert _copies(cur) == copies
    cur.execute("SELECT count(*) FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id "
                "WHERE av.album_id = %s", (bucket,))
    assert cur.fetchone() == (5,)


def test_a_numbered_untagged_album_a_release_folder_and_a_pile_naming_no_artist_stay(cur, library, template):
    _clean(cur)
    for n, name in enumerate(("Kukushka", "Gruppa Krovi", "Zvezda"), 1):
        _flac(template, library / "Kino" / f"{n:02d}.flac", name, "Kino", track=n)
    for name in ("Surface", "Ghost"):
        _flac(template, library / "Aero Chord" / "Surface EP" / f"{name}.flac", name, "Aero Chord")
    for a in ("Ana", "Bo", "Cy"):
        _flac(template, library / "Trap" / "[VA]" / f"{a}.flac", f"{a} Song", a, album=f"{a} EP", track=1)
    _scan()
    copies = _copies(cur)
    assert copies["Music/Kino"][:3] == (str(album_uuid("Kino", "Kino")), "Kino", False)
    assert copies["Aero Chord/Surface EP"][:3] == (str(album_uuid("Surface EP", "Aero Chord")), "Surface EP",
                                                    False)
    assert copies["Trap/[VA]"][:3] == (str(album_uuid("[VA]", VARIOUS_ARTISTS)), "[VA]", False)
    cur.execute("SELECT count(*) FROM albums WHERE loose")
    assert cur.fetchone() == (0,)


def test_a_disc_ripped_without_a_name_is_the_album_of_its_folder(cur, library, template, monkeypatch):
    """Discs tagged "Unknown Artist / Unknown Album / Track 1…" in folders of
    their own were one album in as many copies (CANON-MEND-2, M6). One read so
    before is put right as its folder is read again, here for a new file in
    it; its tracks keep their ids, and a second scan moves nothing."""
    def rip(folder, numbers=(1, 2)):
        for n in numbers:
            _flac(template, library / folder / f"{n:02d}.flac", f"Track {n}", "Unknown Artist",
                  album="Unknown Album", track=n)
    _clean(cur)
    rip("Tape 1")
    rip("Tape 2")
    real = _old_rule(monkeypatch)
    _scan()
    monkeypatch.setattr(scanner, "assign_dir_albums", real)
    one = _copies(cur)
    assert {c[1] for c in one.values()} == {"Unknown Album"} and len({c[0] for c in one.values()}) == 1
    tracks = _track_ids(cur)
    rip("Tape 1", (3,))
    rip("Tape 3")
    _scan()
    assert {d: c[1] for d, c in _copies(cur).items()} == {
        "Music/Tape 1": "Tape 1", "Music/Tape 2": "Unknown Album", "Music/Tape 3": "Tape 3"}
    assert set(tracks) <= set(_track_ids(cur))
    rip("Tape 2", (3,))
    _scan()
    apart = _copies(cur)
    assert {d: c[1] for d, c in apart.items()} == {f"Music/Tape {n}": f"Tape {n}" for n in (1, 2, 3)}
    assert _scan()["added"] == 0 and _copies(cur) == apart


def test_the_data_step_moves_what_the_rule_makes_loose_once_and_no_track_id(cur, library, template,
                                                                             monkeypatch):
    """loose_tracks_v1 on a library an older scan read: the copies the rule
    now makes loose go to the bucket through the one mover; a copy whose
    album the canon bound, a release's folder and the rest stay; the tracks
    keep their ids; a session's album follows the rename; a second run
    moves nothing."""
    _clean(cur)
    _aero_chord(template, library)
    for name in ("North", "South"):
        _flac(template, library / "Bo" / f"{name}.flac", name, "Bo")
    for name in ("Surface", "Ghost"):
        _flac(template, library / "Aero Chord" / "Surface EP" / f"{name}.flac", name, "Aero Chord")
    real = _old_rule(monkeypatch)
    _scan()
    monkeypatch.setattr(scanner, "assign_dir_albums", real)
    before = _copies(cur)
    old = before["Music/Aero Chord"][0]
    assert before["Music/Aero Chord"][:3] == (str(album_uuid("Aero Chord", "Aero Chord")), "Aero Chord", False)
    assert before["Aero Chord/[TR24]"][1] == "[TR24]"
    # Bo's folder album the canon bound stays; Aero Chord's the AI canon
    # judged keeps no copy out (§9)
    # Bo's copy an older scan credited to its first file's guest: still the
    # copy the canon bound
    cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' WHERE id = %s",
                (RG, before["Music/Bo"][0]))
    cur.execute("UPDATE album_variants SET raw_artist = 'Bo feat. Mo' WHERE album_id = %s",
                (before["Music/Bo"][0],))
    cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'ai', release_year = 2016 "
                "WHERE id = %s", (str(uuid.uuid4()), old))
    cur.execute("UPDATE album_variants SET release_mbid = %s, edition = 'Deluxe' WHERE album_id = %s",
                (str(uuid.uuid4()), old))
    cur.execute("INSERT INTO album_descriptions (album_id, source, content) VALUES (%s, 'agent', 'An EP.')",
                (old,))
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (old,))
    session = str(uuid.uuid4())
    cur.execute("INSERT INTO listening_sessions (id, origin, title, origin_album_id) "
                "VALUES (%s, 'album', 'Aero Chord', %s)", (session, old))
    ids = _track_ids(cur)

    assert scanner.move_loose_tracks() == {"copies": 2, "files": 4, "albums_touched": 3}
    bucket = str(loose_album_uuid("Aero Chord"))
    after = _copies(cur)
    assert after["Music/Aero Chord"] == (bucket, LOOSE_NAME, True, None, None, LOOSE, "Aero Chord")
    assert after["Aero Chord/[TR24]"] == (bucket, LOOSE_NAME, True, None, None, LOOSE, "Aero Chord")
    assert after["Music/Bo"] == (before["Music/Bo"][0], "Bo", False, RG, "overlap_verified", "Bo", "Bo feat. Mo")
    assert after["Aero Chord/Surface EP"] == before["Aero Chord/Surface EP"]
    cur.execute("SELECT count(*) FROM albums WHERE id = ANY(%s::uuid[])",
                ([old, before["Aero Chord/[TR24]"][0]],))
    assert cur.fetchone() == (0,)
    cur.execute("SELECT release_year FROM albums WHERE id = %s", (bucket,))
    assert cur.fetchone() == (None,)
    cur.execute("""SELECT (SELECT count(*) FROM album_descriptions WHERE album_id = %(b)s),
                          (SELECT count(*) FROM seed_picks WHERE album_id = %(b)s),
                          (SELECT count(*) FROM album_variants WHERE album_id = %(b)s
                              AND (release_mbid IS NOT NULL OR edition IS NOT NULL))""", {"b": bucket})
    assert cur.fetchone() == (0, 0, 0)
    cur.execute("SELECT origin_album_id::text FROM listening_sessions WHERE id = %s", (session,))
    assert cur.fetchone() == (bucket,)
    assert _track_ids(cur) == ids

    assert scanner.move_loose_tracks() == {"copies": 0, "files": 0, "albums_touched": 0}
    # a re-read of the folders places every file where the step did
    for f in sorted((library / "Aero Chord").rglob("*.flac")):
        _tag(f, genre="Trap")
    _scan()
    assert _copies(cur) == after


def test_an_artist_rename_rekeys_the_bucket_and_a_renormalisation_keeps_it(cur, library, template):
    from canon.identity import recanonicalize_artist
    from canon.migrations import _renormalize_albums, _verify_identities
    from database import SessionLocal
    _clean(cur)
    _aero_chord(template, library)
    _scan()
    with SessionLocal() as db:
        assert _verify_identities(db)["albums_single_primary"] == 0
        assert _renormalize_albums(db, dry_run=True)["changing"] == 0
        recanonicalize_artist(db, artist_uuid("Aero Chord"), "Aero Chord Music", rekey=True)
        db.commit()
    renamed = str(loose_album_uuid("Aero Chord Music"))
    assert {v[:3] for v in _copies(cur).values()} == {(renamed, LOOSE_NAME, True)}
    with SessionLocal() as db:
        assert _verify_identities(db)["albums_single_primary"] == 0
        assert _renormalize_albums(db, dry_run=True)["changing"] == 0
    # a file read later joins the copy its folder holds: the album keeps the
    # credit the canon gave it, the tags' old name is no second one
    _flac(template, library / "Aero Chord" / "Ascend.flac", "Ascend", "Aero Chord")
    assert _scan()["added"] == 1
    assert {v[:3] for v in _copies(cur).values()} == {(renamed, LOOSE_NAME, True)}
    cur.execute("SELECT a.name FROM album_artists aa JOIN artists a ON a.id = aa.artist_id "
                "WHERE aa.album_id = %s", (renamed,))
    assert cur.fetchall() == [("Aero Chord Music",)]


# -- the canon's last word (§9) ------------------------------------------------

@pytest.fixture
def node(cur, library, scratch_dsn, monkeypatch):
    import mb_fakes
    from desktop.p2p import mb_asks
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    mb_fakes.FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as c:
        c.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"20261121-002203\"') "
                  "ON CONFLICT DO NOTHING", (mb_asks.DUMP_MARKER,))
    _clean(cur)
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


TITLES = ("Northern Lights", "Glass Harbour", "Quiet Engines")


def _release(cur, titles=TITLES):
    """MusicBrainz's "Album Title" by Artist: `titles`, 3 s each, as the files."""
    from mb_fakes import Slice
    s = Slice(cur)
    credit = s.credit((s.artist(ARTIST_MBID, "Artist"), "Artist"))
    s.release(str(uuid.uuid4()), "Album Title", s.release_group(RG, "Album Title", credit), credit,
              [(t, 3000, str(uuid.uuid4())) for t in titles])


def _apply():
    from canon import content
    return content.apply_artist(str(artist_uuid("Artist")), "Artist")


def _layout(template, library):
    """Artist/Album Title/[TR24]: a whole album with no album tag and no
    numbers; and a stray single in the artist's own folder."""
    for t in TITLES:
        _flac(template, library / "Artist" / "Album Title" / "[TR24]" / f"{t}.flac", t, "Artist")
    _flac(template, library / "Artist" / "Stray.flac", "Stray", "Artist")


def test_a_copy_the_cascade_binds_leaves_the_loose_tracks_under_its_folder_s_name(node, cur, library, template):
    _layout(template, library)
    _scan()
    bucket = str(loose_album_uuid("Artist"))
    assert {v[0] for v in _copies(cur).values()} == {bucket}

    # no MusicBrainz row names the artist yet: nothing is lifted
    assert _apply()["lifted"] == 0
    with node.cursor() as c:
        _release(c)
    st = _apply()
    assert st["lifted"] == 1
    lifted = str(album_uuid("Album Title", "Artist"))
    copies = _copies(cur)
    assert copies["Album Title/[TR24]"] == (lifted, "Album Title", False, RG, "overlap_verified",
                                           "Album Title", "Artist")
    assert copies["Music/Artist"] == (bucket, LOOSE_NAME, True, None, None, LOOSE, "Artist")
    cur.execute("""SELECT count(*) FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                    WHERE av.album_id = %s AND mf.recording_mbid IS NOT NULL""", (lifted,))
    assert cur.fetchone() == (3,)

    # it stays out: a re-read of its folder, and the canon again
    for t in TITLES:
        _tag(library / "Artist" / "Album Title" / "[TR24]" / f"{t}.flac", genre="Ambient")
    assert _scan()["reread"] == 3
    assert _copies(cur) == copies
    assert _apply()["lifted"] == 0
    assert _copies(cur) == copies


def test_a_copy_the_cascade_does_not_bind_stays_in_the_loose_tracks(node, cur, library, template):
    _layout(template, library)
    _scan()
    with node.cursor() as c:
        _release(c, ("Other One", "Other Two", "Other Three"))
    assert _apply()["lifted"] == 0
    bucket = str(loose_album_uuid("Artist"))
    assert {v[:4] for v in _copies(cur).values()} == {(bucket, LOOSE_NAME, True, None)}


def test_a_copy_holding_another_artist_s_track_is_no_release_of_his(node, cur, library, template):
    """The lift moves the whole folder: a copy that holds the artist's whole
    release and a guest's track besides (an artist's remixes and features,
    Q3) is not lifted on his tracks alone; without the guest's it is."""
    for t in TITLES:
        _flac(template, library / "Artist" / f"{t}.flac", t, "Artist", album=f"{t} (Single)")
    _flac(template, library / "Artist" / "Guest Song.flac", "Guest Song", "Guest", album="Guest Single")
    _scan()
    bucket = str(loose_album_uuid("Artist"))
    assert {v[:2] for v in _copies(cur).values()} == {(bucket, LOOSE_NAME)}
    with node.cursor() as c:
        _release(c)
    assert _apply()["lifted"] == 0
    assert {v[:2] for v in _copies(cur).values()} == {(bucket, LOOSE_NAME)}
    # without the guest's file (gone from the catalogue) the copy is his
    # release, whose whole tracklist needs no title to pass the gate
    cur.execute("DELETE FROM media_files WHERE file_path LIKE %s", ("%/Guest Song.flac",))
    assert _apply()["lifted"] == 1
    assert _copies(cur)["Music/Artist"][:4] == (str(album_uuid("Artist", "Artist")), "Artist", False, RG)


@pytest.mark.parametrize("folder, more, lifted", (
    ("Night Works", 1, False), ("Night Works", 0, True), ("Album Title", 1, True), ("Album Title II", 1, True)))
def test_a_record_of_three_songs_of_four_lifts_no_copy_of_another_name(node, cur, library, template, folder, more, lifted):
    """CANON-FLOOR-1. The songs have MusicBrainz's recordings where they lie."""
    for t in TITLES + ("Reel 9",)[:more]:
        _flac(template, library / "Artist" / folder / "[TR24]" / f"{t}.flac", t, "Artist")
    _flac(template, library / "Artist" / "Stray.flac", "Stray", "Artist")
    _scan()
    bucket = str(loose_album_uuid("Artist"))
    with node.cursor() as c:
        _release(c)
    for once in (lifted, False):
        assert _apply()["lifted"] == once
        assert _copies(cur)[f"{folder}/[TR24]"][:4] == (
            (str(album_uuid(folder, "Artist")), folder, False, RG) if lifted else (bucket, LOOSE_NAME, True, None))
        cur.execute("SELECT count(*) FROM media_files WHERE recording_mbid IS NOT NULL")
        assert cur.fetchone() == (3,)


def test_the_canon_never_gives_the_loose_tracks_a_group(node, cur, library, template):
    """Two folders of singles whose tracks together are one release: the
    bucket's tracks bind their recordings as any album's do, but neither
    copy covers the release alone, so nothing lifts, and no tier gives the
    bucket the group its tracks cover — the cascade, the positional tier;
    and it is never arriving, whatever its files' totals say."""
    from canon import content, positional
    four = TITLES + ("Low Tide",)
    for n, t in enumerate(four):
        folder = library / "Artist" if n < 2 else library / "Artist" / "[TR24]"
        _flac(template, folder / f"{t}.flac", t, "Artist", album=f"{t} (Single)", track=n % 2 + 1, totals=9)
    _scan()
    bucket = str(loose_album_uuid("Artist"))
    assert {v[0] for v in _copies(cur).values()} == {bucket}
    with node.cursor() as c:
        _release(c, four)
    plan = content.resolve_artist(str(artist_uuid("Artist")), "Artist")
    entry = next(a for a in plan["albums"] if a["album_id"] == bucket)
    assert entry["verified"] and entry["rg_mbid"] is None and plan["lifts"] == []
    content.apply_artist(str(artist_uuid("Artist")), "Artist", plan)
    assert content.arriving_albums([bucket]) == set()
    assert positional.run()["copies"] == 0
    cur.execute("SELECT musicbrainz_id, mb_match_confidence, loose FROM albums WHERE id = %s", (bucket,))
    assert cur.fetchone() == (None, None, True)
    cur.execute("""SELECT count(*) FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                    WHERE av.album_id = %s AND mf.recording_mbid IS NOT NULL""", (bucket,))
    assert cur.fetchone() == (4,)
    with pytest.raises(Exception, match="chk_albums_loose_ungrouped"):
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (RG, bucket))


# -- an import and a lift of one folder, one after the other (L6) --------------

WAIT = 30.0


def _until(pred, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _stripes(cur, granted: bool):
    """The folder stripes held (or waited for) in this database: (pid, stripe)."""
    cur.execute("""SELECT pid, objid::bigint FROM pg_locks
                    WHERE locktype = 'advisory' AND objsubid = 2 AND classid = %s::oid AND granted = %s
                      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                    ORDER BY objid""", (scanner.FOLDER_LOCK_CLASS, granted))
    return cur.fetchall()


def _in_thread(fn, out: dict, key: str) -> threading.Thread:
    def run():
        try:
            out[key] = fn()
        except Exception as e:      # the test's assert reads it
            out[key] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


@pytest.mark.parametrize("first", ["the import", "the lift"])
def test_an_import_and_a_lift_of_one_folder_take_turns(node, cur, library, template, monkeypatch, first):
    """A file arrives in a folder whose copy the canon is about to lift, and
    the two take turns on its stripe. The import first: the lift waits from
    its classification to its last write, finds the copy other than the one
    the cascade asked and leaves it whole, its artist asked again. The lift
    first: the import waits, reads the verdict, and the new file goes with
    the lifted copy. Either way no copy of the folder is left in the loose
    tracks beside another."""
    from canon import content
    for t in TITLES:
        _flac(template, library / "Artist" / f"{t}.flac", t, "Artist", album=f"{t} (Single)")
    _scan()
    with node.cursor() as c:
        _release(c)
    aid = str(artist_uuid("Artist"))
    plan = content.resolve_artist(aid, "Artist")
    assert [c["directory_path"].rsplit("/", 1)[-1] for c in plan["lifts"]] == ["Artist"]
    _flac(template, library / "Artist" / "Late.flac", "Late", "Artist", album="Late (Single)")

    entered, go = threading.Event(), threading.Event()
    paused_at = "import_metadata" if first == "the import" else "move_albums"
    real = getattr(scanner, paused_at)

    def paused(*a, **kw):
        if not entered.is_set():
            entered.set()
            assert go.wait(WAIT)
        return real(*a, **kw)
    monkeypatch.setattr(scanner, paused_at, paused)
    out: dict = {}

    def scan():
        return _in_thread(_scan, out, "scan")

    def lift():
        return _in_thread(lambda: content.apply_artist(aid, "Artist", plan), out, "apply")
    order = [scan, lift] if first == "the import" else [lift, scan]
    threads = [order[0]()]
    assert entered.wait(WAIT)            # the first holds the stripe
    threads.append(order[1]())
    assert _until(lambda: len(_stripes(cur, granted=False)) == 1)   # the second waits on it
    go.set()
    for t in threads:
        t.join(WAIT)
    assert out["scan"]["added"] == 1
    st = out["apply"]
    assert not isinstance(st, Exception), st
    cur.execute("""SELECT al.id::text, al.loose, count(DISTINCT av.id), count(*) FROM media_files mf
                     JOIN album_variants av ON av.id = mf.album_variant_id JOIN albums al ON al.id = av.album_id
                    GROUP BY al.id, al.loose""")
    held = cur.fetchall()
    if first == "the import":
        assert (st["lifted"], st["ask_again"]) == (0, 1)
        assert held == [(str(loose_album_uuid("Artist")), True, 1, 4)]
    else:
        assert (st["lifted"], st["ask_again"]) == (1, 0)
        assert held == [(str(album_uuid("Artist", "Artist")), False, 1, 4)]
    assert _stripes(cur, granted=True) == []


def test_two_importers_take_their_stripes_in_one_order(cur, scratch_dsn):
    """Two imports of the same two folders, named in opposite orders, while
    a third session holds the lower stripe: both wait for it holding
    nothing, and both then run — neither holds a stripe the other waits
    for."""
    import psycopg2
    sink = scanner.LOCAL_FILES
    by_stripe: dict = {}
    for n in range(64):
        by_stripe.setdefault(scanner.folder_stripe(sink, f"/Music/Folder {n}"), f"/Music/Folder {n}")
    (stripe, low), (_, high) = sorted(by_stripe.items())[:2]

    def enter(order) -> bool:
        with scanner.folder_stripes(sink, order):
            return True
    holder = psycopg2.connect(scratch_dsn)
    holder.autocommit = True
    try:
        with holder.cursor() as c:
            c.execute("SELECT pg_advisory_lock(%s, %s)", (scanner.FOLDER_LOCK_CLASS, stripe))
        out: dict = {}
        threads = [_in_thread(lambda: enter([high, low]), out, "a"),
                   _in_thread(lambda: enter([low, high]), out, "b")]
        assert _until(lambda: len(_stripes(cur, granted=False)) == 2)
        assert [s for _pid, s in _stripes(cur, granted=True)] == [stripe]
        with holder.cursor() as c:
            c.execute("SELECT pg_advisory_unlock(%s, %s)", (scanner.FOLDER_LOCK_CLASS, stripe))
        for t in threads:
            t.join(WAIT)
        assert out == {"a": True, "b": True}
        assert _stripes(cur, granted=True) == [] and _stripes(cur, granted=False) == []
    finally:
        holder.close()


def test_an_import_that_fails_midway_holds_no_stripe(cur, library, template, monkeypatch):
    _clean(cur)
    _aero_chord(template, library)
    real = scanner.import_metadata

    def failing(*a, **kw):
        real(*a, **kw)
        raise RuntimeError("cut short")
    monkeypatch.setattr(scanner, "import_metadata", failing)
    with pytest.raises(RuntimeError, match="cut short"):
        _scan()
    cur.execute("SELECT count(*) FROM media_files")
    assert cur.fetchone() == (4,)       # what it committed before it failed stays
    assert _stripes(cur, granted=True) == []


# -- a share carries the kind (D3) ----------------------------------------------

def test_a_share_carries_the_kind_and_a_scan_corrects_a_row_from_before(cur, library, template, scratch_dsn):
    import psycopg2
    import seed_export
    import seed_import
    _clean(cur)
    _aero_chord(template, library)
    _scan()
    bucket = str(loose_album_uuid("Aero Chord"))
    conn = psycopg2.connect(scratch_dsn)
    try:
        rows = dict(seed_export.structural_sections(conn, [bucket], [], []))["albums"]
        conn.rollback()
        assert [(r["id"], r["title"], r["loose"], r["musicbrainz_id"]) for r in rows] == \
            [(bucket, LOOSE_NAME, True, None)]
        for before_the_kind in (False, True):
            cur.execute("TRUNCATE tracks, albums, artists CASCADE")
            row = {k: v for k, v in rows[0].items() if not (before_the_kind and k == "loose")}
            seed_import.insert_structural(conn, {"albums": [row]}, fold=False)
            cur.execute("SELECT loose, imported FROM albums WHERE id = %s", (bucket,))
            assert cur.fetchone() == (not before_the_kind, True)
        # a bundle that names a group with an artist's loose tracks: another
        # node's word, dropped at the door, the rest of the batch kept
        cur.execute("TRUNCATE tracks, albums, artists CASCADE")
        other = {**rows[0], "id": str(uuid.uuid4()), "title": "Kino", "loose": False,
                 "musicbrainz_id": RG, "mb_match_confidence": "overlap_verified"}
        seed_import.insert_structural(
            conn, {"albums": [{**rows[0], "musicbrainz_id": RG, "mb_match_confidence": "overlap_verified"},
                              other]}, fold=False)
        cur.execute("SELECT id::text, loose, musicbrainz_id::text, mb_match_confidence::text FROM albums "
                    "ORDER BY loose")
        assert cur.fetchall() == [(other["id"], False, RG, "overlap_verified"), (bucket, True, None, None)]
    finally:
        conn.close()
    # a row a bundle from before the kind brought takes it from the files' scan
    _scan()
    cur.execute("SELECT loose, title FROM albums WHERE id = %s", (bucket,))
    assert cur.fetchone() == (True, LOOSE_NAME)
    assert {v[0] for v in _copies(cur).values()} == {bucket}
