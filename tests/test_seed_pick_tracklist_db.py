"""A seed pick's tracklist is MusicBrainz's as the master derives it
(CARRY-BY-ID-1): the master's discography run writes it over the rows it
wrote — its own mint of another release, a copy's tags of before — for a
pick owned or not, and writes nothing where the rows already are its places;
for a pick held as a copy, the edition holding the copy's recordings. A
receiver takes it whole from the seed and its run never re-mints it (a
re-mint would re-key the author's tracks and shed the seals of their
analysis). The seed's import lands a pick's tracklist as the bundle states
it, and a bundle of seed v4's shape (seal columns on its albums and slots)
still imports. The release a pick's manifest entry names is the pick's
tracklist, and nothing else's (SEED-V5-2). On a real PostgreSQL built from the migrations, a node with the
dump (tests/mb_fakes.py) — skipped without a cluster."""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice  # noqa: E402

ARTIST = "Nadia Reid"
A = "5a1d0000-0000-4000-8000-000000000101"
RG = "5a1d0000-0000-4000-8000-000000000111"
R = "5a1d0000-0000-4000-8000-000000000121"
REC1 = "5a1d0000-0000-4000-8000-000000000131"
REC2 = "5a1d0000-0000-4000-8000-000000000132"
REC3 = "5a1d0000-0000-4000-8000-000000000133"
R2 = "5a1d0000-0000-4000-8000-000000000122"
R3 = "5a1d0000-0000-4000-8000-000000000123"
SEAL = {"author_pubkey": "ab" * 32, "signature": "cd" * 64}


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node with the dump: the release group RG of ARTIST, one release of
    two tracks."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE seed_picks")
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"test\"')")
        s = Slice(cur)
        c = s.credit((s.artist(A, ARTIST), ARTIST))
        s.release(R, "Out of My Province", s.release_group(RG, "Out of My Province", c), c,
                  [("Get the Devil Out", 200000, REC1), ("Other Side", 180000, REC2)])
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def master(monkeypatch):
    """This process decided it is the master (the seed's author)."""
    from desktop.p2p import master_node
    monkeypatch.setattr(master_node, "_role", True)


def _bound(cur, artist_id: str) -> None:
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                (A, artist_id))


def _pick(cur, album_id: str) -> None:
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (album_id,))


def _slots(cur, album_id: str) -> list:
    cur.execute("""SELECT atr.position, t.title, atr.recording_mbid::text, atr.length_ms
                     FROM album_tracks atr JOIN tracks t ON t.id = atr.track_id
                    WHERE atr.album_id = %s ORDER BY atr.disc, atr.position""", (album_id,))
    return cur.fetchall()


def _written(cur, album_id: str) -> list:
    cur.execute("SELECT updated_at FROM album_tracks WHERE album_id = %s ORDER BY position", (album_id,))
    return cur.fetchall()


MUSICBRAINZ = [(1, "Get the Devil Out", REC1, 200000), (2, "Other Side", REC2, 180000)]


def _pick_with_rows(cur, imported: bool) -> tuple:
    """A pick with no copy holding rows that are not the release's places:
    one too long, one beside the release's last place."""
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    aid = str(artist_uuid(ARTIST))
    album = str(album_uuid("Out of My Province", ARTIST))
    stray = str(track_uuid("Hidden Track", ARTIST))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, ARTIST))
    _bound(cur, aid)
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) "
                "VALUES (%s, 'Out of My Province', %s, %s)", (album, RG, imported))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (album, aid))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Get the Devil Out'), (%s, 'Hidden Track')",
                (str(track_uuid("Get the Devil Out", ARTIST)), stray))
    cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid,
                                             length_ms, imported)
                   VALUES (%s, %s, 1, 1, %s, 205000, %s), (%s, %s, 1, 3, NULL, 60000, %s)""",
                (album, str(track_uuid("Get the Devil Out", ARTIST)), REC1, imported,
                 album, stray, imported))
    _pick(cur, album)
    return aid, album


def test_a_picks_tracklist_is_written_whole_over_the_rows_it_held_and_once(node, master):
    """A pick with no copy, holding the master's own rows of another
    release: the run writes MusicBrainz's tracklist whole; the next writes
    nothing."""
    from discography import sync_artist_discography
    with node.cursor() as cur:
        aid, album = _pick_with_rows(cur, imported=False)

    first = sync_artist_discography(aid, ARTIST)
    assert (first["status"], first["picks"]) == ("success", 1)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        written = _written(cur, album)

    again = sync_artist_discography(aid, ARTIST)
    assert (again["status"], again["picks"], again["tracks"]) == ("success", 0, 0)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ and _written(cur, album) == written


@pytest.mark.parametrize("imported", [True, False], ids=["seeds", "unmarked"])
def test_a_receivers_run_never_re_mints_a_pick(node, imported):
    """The same rows on a node that is not the master — the seed's, or rows
    a 0.3.6 settle made unmarked: the tracklist stands, its tracks keep their
    ids (and their analysis its seals)."""
    from discography import sync_artist_discography
    with node.cursor() as cur:
        aid, album = _pick_with_rows(cur, imported=imported)
        held = _slots(cur, album)

    run = sync_artist_discography(aid, ARTIST)
    assert (run["status"], run["picks"]) == ("success", 0)
    with node.cursor() as cur:
        assert _slots(cur, album) == held


def test_a_copied_picks_tracklist_is_the_edition_its_files_hold(node, master):
    """Two editions of two tracks and one of three: with its copy's files not
    bound yet the pick is the two (the most releases' shape); once they are
    — their recordings all on the three — the next run makes it the three,
    on the files' own tracks."""
    from discography import sync_artist_discography
    from mb_fakes import Slice as S
    with node.cursor() as cur:
        cur.execute("SELECT release_group, artist_credit FROM mb_release WHERE gid = %s", (R,))
        group, credit = cur.fetchone()
        s = S(cur)
        s.release(R2, "Out of My Province", group, credit,
                  [("Get the Devil Out", 200000, REC1), ("Other Side", 180000, REC2)])
        s.release(R3, "Out of My Province", group, credit,
                  [("Get the Devil Out", 200000, REC1), ("Other Side", 180000, REC2),
                   ("Bonus Demo", 100000, REC3)])
        lib = Library(cur, ARTIST)
        _bound(cur, lib.id)
        album = lib.album("Out of My Province", [("Get the Devil Out", 200.0), ("Other Side", 180.0),
                                                 ("Bonus Demo", 100.0)])
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (RG, album))
        _pick(cur, album)
        cur.execute("SELECT mf.track_id::text, t.title FROM media_files mf JOIN tracks t ON t.id = mf.track_id")
        files = {title: tid for tid, title in cur.fetchall()}

    # the files not bound yet: the most releases' shape
    run = sync_artist_discography(lib.id, ARTIST)
    assert (run["status"], run["picks"]) == ("success", 1)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("""UPDATE media_files mf SET recording_mbid = v.rec::uuid
                         FROM tracks t, (VALUES ('Get the Devil Out', %s), ('Other Side', %s),
                                                ('Bonus Demo', %s)) v(title, rec)
                        WHERE t.id = mf.track_id AND t.title = v.title""", (REC1, REC2, REC3))

    # bound: the edition they hold, at the artist's next run
    run = sync_artist_discography(lib.id, ARTIST)
    assert (run["status"], run["picks"]) == ("success", 1)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ + [(3, "Bonus Demo", REC3, 100000)]
        cur.execute("SELECT position, track_id::text FROM album_tracks WHERE album_id = %s ORDER BY position",
                    (album,))
        assert cur.fetchall() == [(1, files["Get the Devil Out"]), (2, files["Other Side"]),
                                  (3, files["Bonus Demo"])]


def test_a_copied_picks_tracklist_is_musicbrainzs_on_its_files_tracks_and_a_bonus_file_writes_no_slot(node, master):
    """A pick the node holds a copy of, with a bonus track MusicBrainz's
    release has not: the tracklist is MusicBrainz's two places, on the
    copy's own tracks; the bonus file keeps its track and has no slot; the
    next run writes nothing (it compares places, never the tracks a copy's
    files hold)."""
    from discography import sync_artist_discography
    with node.cursor() as cur:
        lib = Library(cur, ARTIST)
        _bound(cur, lib.id)
        album = lib.album("Out of My Province", [("Get the Devil Out", 200.0), ("Other Side", 180.0),
                                                 ("Bonus Demo", 100.0)])
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (RG, album))
        _pick(cur, album)
        cur.execute("SELECT mf.track_id::text, t.title FROM media_files mf JOIN tracks t ON t.id = mf.track_id")
        files = {title: tid for tid, title in cur.fetchall()}

    first = sync_artist_discography(aid := lib.id, ARTIST)
    assert (first["status"], first["picks"]) == ("success", 1)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("SELECT position, track_id::text FROM album_tracks WHERE album_id = %s ORDER BY position",
                    (album,))
        assert cur.fetchall() == [(1, files["Get the Devil Out"]), (2, files["Other Side"])]
        cur.execute("SELECT count(*) FROM media_files WHERE track_id = %s", (files["Bonus Demo"],))
        assert cur.fetchone() == (1,)
        written = _written(cur, album)

    again = sync_artist_discography(aid, ARTIST)
    assert (again["status"], again["picks"]) == ("success", 0)
    with node.cursor() as cur:
        assert _written(cur, album) == written


def _two_editions(cur) -> tuple:
    """The group's releases of two tracks (R, R2) and of three (R3), a copy of
    the pick whose files are bound to the three, and another card of the same
    group with the same files. (artist, pick, the other card)."""
    cur.execute("SELECT release_group, artist_credit FROM mb_release WHERE gid = %s", (R,))
    group, credit = cur.fetchone()
    s = Slice(cur)
    for gid, extra in ((R2, []), (R3, [("Bonus Demo", 100000, REC3)])):
        s.release(gid, "Out of My Province", group, credit,
                  [("Get the Devil Out", 200000, REC1), ("Other Side", 180000, REC2)] + extra)
    lib = Library(cur, ARTIST)
    _bound(cur, lib.id)
    files = [("Get the Devil Out", 200.0), ("Other Side", 180.0), ("Bonus Demo", 100.0)]
    album, other = lib.album("Out of My Province", files), lib.album("Out of My Province (Deluxe)", files)
    cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id IN (%s, %s)", (RG, album, other))
    cur.execute("""UPDATE media_files mf SET recording_mbid = v.rec::uuid
                     FROM tracks t, (VALUES ('Get the Devil Out', %s), ('Other Side', %s),
                                            ('Bonus Demo', %s)) v(title, rec)
                    WHERE t.id = mf.track_id AND t.title = v.title""", (REC1, REC2, REC3))
    _pick(cur, album)
    return lib.id, album, other


def _names(monkeypatch, release: str) -> dict:
    """The manifest, whose one pick names `release`."""
    import seed_manifest
    manifest = {"picks": [{"rank": 1, "tier": 1, "artist": ARTIST, "title": "Out of My Province",
                           "release": release}]}
    monkeypatch.setattr(seed_manifest, "load", lambda: manifest)
    return manifest


def _copies(cur) -> list:
    cur.execute("""SELECT al.id::text, mf.track_number, mf.track_id::text, mf.recording_mbid::text, al.title,
                          al.musicbrainz_id::text
                     FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                     JOIN albums al ON al.id = av.album_id ORDER BY 1, 2""")
    return cur.fetchall()


def _edition_words(conn, manifest: dict) -> list:
    """What the seed's report says of the pick's release."""
    import seed_export
    fatal, _warns, _report = seed_export._coverage(conn, seed_export._resolve_picks(conn, manifest))
    return [f for f in fatal if "manifest names" in f]


def test_the_release_a_pick_names_is_its_tracklist_whatever_its_copy_holds(node, master, monkeypatch):
    """The copy's files hold the release of three; the manifest names one of
    two: the pick's tracklist is the two, on the files' own tracks. The copy
    and the other card of the group stay as the canon has them, the next run
    writes nothing, and the report, which said the tracklist was another
    release's, has nothing to say."""
    from discography import sync_artist_discography
    with node.cursor() as cur:
        aid, album, other = _two_editions(cur)
        copies = _copies(cur)
    assert sync_artist_discography(aid, ARTIST)["picks"] == 1
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ + [(3, "Bonus Demo", REC3, 100000)]
        elsewhere = _slots(cur, other)

    manifest = _names(monkeypatch, R2)
    assert _edition_words(node, manifest) == [
        f"# 1 {ARTIST} — Out of My Province: its tracklist is not the release's the manifest names, {R2} "
        "— run --derive"]
    assert sync_artist_discography(aid, ARTIST)["picks"] == 1
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("SELECT track_id::text FROM album_tracks WHERE album_id = %s ORDER BY position", (album,))
        assert [t for t, in cur.fetchall()] == [t for a, _, t, *_ in copies if a == album][:2]
        assert (_copies(cur), _slots(cur, other)) == (copies, elsewhere)
        written = _written(cur, album)
    assert _edition_words(node, manifest) == []
    assert sync_artist_discography(aid, ARTIST)["picks"] == 0
    with node.cursor() as cur:
        assert _written(cur, album) == written


@pytest.mark.parametrize("why", ["unknown", "another group's", "a slot untimed"])
def test_a_named_release_that_is_not_here_is_an_error_and_never_another_release(
        node, master, monkeypatch, caplog, why):
    """The pick keeps the rows it has: no fall back to the likeness, which
    would ship another edition with no word."""
    from discography import sync_artist_discography
    absent = "5a1d0000-0000-4000-8000-0000000001ff"
    with node.cursor() as cur:
        aid, album = _pick_with_rows(cur, imported=False)
        held = _slots(cur, album)
        if why != "unknown":
            cur.execute("SELECT release_group, artist_credit FROM mb_release WHERE gid = %s", (R,))
            group, credit = cur.fetchone()
            s, tracks = Slice(cur), [("Get the Devil Out", 200000, REC1), ("Other Side", 180000, REC2)]
            if why == "another group's":
                group = s.release_group("5a1d0000-0000-4000-8000-000000000112", "Elsewhere", credit)
            else:
                tracks.append(("Bonus Demo", None, REC3))
            s.release(absent, "Out of My Province", group, credit, tracks)
    manifest = _names(monkeypatch, absent)

    run = sync_artist_discography(aid, ARTIST)

    assert (run["status"], run["picks"]) == ("success", 0)
    with node.cursor() as cur:
        assert _slots(cur, album) == held
    assert [r.levelname for r in caplog.records if absent in r.getMessage()] == ["ERROR"]
    assert _edition_words(node, manifest) == [
        f"# 1 {ARTIST} — Out of My Province: the manifest names the release {absent}, which MusicBrainz's "
        "data here does not hold as a fully timed release of the album's group"]


def test_a_master_without_the_dump_asks_musicbrainz_for_the_named_release_alone(node, master, monkeypatch):
    """On slices the release is MusicBrainz's answer: until it is here the
    pick keeps its rows and the report says what it waits for; then the
    tracklist is that release's, though the slice's likeness is another's."""
    import mb_answers
    from discography import named_edition
    from mb_fakes import credit, drain
    fake = FakeMusicBrainz()
    fake.install(monkeypatch)
    fake.artist(A, ARTIST)
    by = credit((ARTIST, A))
    fake.release_group(RG, "Out of My Province", by)
    for gid, title, length in ((REC1, "Get the Devil Out", 200000), (REC2, "Other Side", 180000)):
        fake.recording(gid, title, length, by)
    fake.release(R2, "Out of My Province", RG, by,
                 [{"title": "Get the Devil Out", "length": 200000, "recording": REC1},
                  {"title": "Other Side", "length": 180000, "recording": REC2}])
    with node.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
        _aid, album = _pick_with_rows(cur, imported=False)
    manifest = _names(monkeypatch, R2)
    assert _edition_words(node, manifest) == [
        f"# 1 {ARTIST} — Out of My Province: MusicBrainz's answer for the release the manifest names, {R2}, "
        "is not here yet — run --derive"]

    asks = mb_answers.Asks("discography", _aid, mb_answers.PRIORITY_DISCOVERY)
    from canon import confirm
    assert named_edition(RG, R2, asks) is confirm.WAIT
    assert asks.missing == {("release", R2)}
    asks.flush()
    drain()
    named = named_edition(RG, R2, mb_answers.Asks(None, None, mb_answers.PRIORITY_CHECK))
    assert (named["release_mbid"], [t["recording_mbid"] for t in named["tracks"]]) == (R2, [REC1, REC2])


def test_derive_writes_the_picks_on_the_master_alone(node, monkeypatch, capsys):
    """--derive is the discography run of each pick's artist, now, a pick no
    seed brought here yet among them: written once, nothing at the second;
    any other node is told where its picks come from, and keeps them."""
    import json
    import seed_export
    from desktop.p2p import master_node
    monkeypatch.setattr(master_node, "_role", None)
    with node.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key = 'identity.signing_key'")
        _aid, album = _pick_with_rows(cur, imported=False)
        cur.execute("DELETE FROM seed_picks")
        held = _slots(cur, album)
    picks = seed_export._resolve_picks(node, _names(monkeypatch, R))
    assert seed_export.derive(node, picks) == 1
    assert "only the master" in capsys.readouterr().out
    with node.cursor() as cur:
        assert _slots(cur, album) == held
        cur.execute("SELECT count(*) FROM seed_picks")
        assert cur.fetchone() == (0,)
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('identity.signing_key', %s)",
                    (json.dumps(master_node.MASTER_PUBKEY_HEX),))
    for written in (1, 0):
        assert seed_export.derive(node, picks) == 0
        assert capsys.readouterr().out == f"{written} tracklist(s) written\n"
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("SELECT album_id::text, tier, rank FROM seed_picks")
        assert cur.fetchall() == [(album, 1, 1)]
        cur.execute("DELETE FROM user_settings WHERE key = 'identity.signing_key'")


def _bundle(album: str, tracks: list, seals: bool) -> dict:
    """A seed bundle's structure for the pick `album`: MusicBrainz's two
    places; with `seals` in seed v4's shape (its albums and slots carried
    the master's seals)."""
    from uuid_utils import artist_uuid
    aid = str(artist_uuid(ARTIST))
    seal = SEAL if seals else {}
    return {
        "artists": [{"id": aid, "name": ARTIST}],
        "albums": [{"id": album, "title": "Out of My Province", "musicbrainz_id": RG, **seal}],
        "tracks": [{"id": t, "title": title} for t, (_, title, _, _) in zip(tracks, MUSICBRAINZ)],
        "album_tracks": [{"album_id": album, "track_id": t, "disc": 1, "position": pos,
                          "recording_mbid": rec, "length_ms": length, **seal}
                         for t, (pos, _, rec, length) in zip(tracks, MUSICBRAINZ)],
        "track_artists": [{"track_id": t, "artist_id": aid, "role": "primary"} for t in tracks],
        "seed_picks": [{"album_id": album, "tier": 1, "rank": 1}]}


@pytest.mark.parametrize("seals", [False, True], ids=["v5", "v4_shape"])
def test_the_seeds_import_lands_a_picks_tracklist_as_the_bundle_states_it(node, seals):
    """The node holds the pick with a row of another release at place 2 and
    one past the last place; the import leaves the bundle's places alone,
    the stray rows gone, a track nothing holds any more with them, a track
    another album holds kept. A bundle with seal columns imports the same."""
    import seed_import
    from uuid_utils import album_uuid, track_uuid
    album = str(album_uuid("Out of My Province", ARTIST))
    tracks = [str(track_uuid(title, ARTIST)) for _, title, _, _ in MUSICBRAINZ]
    other, stray, kept = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with node.cursor() as cur:
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Out of My Province', %s), "
                    "(%s, 'Elsewhere', NULL)", (album, RG, other))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Stray'), (%s, 'Kept')", (stray, kept))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms)
                       VALUES (%s, %s, 1, 2, 1000), (%s, %s, 1, 7, 1000), (%s, %s, 1, 1, 1000)""",
                    (album, kept, album, stray, other, kept))

    seed_import.insert_structural(node, _bundle(album, tracks, seals), whole_picks=True)

    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("SELECT title FROM tracks WHERE id IN (%s, %s)", (stray, kept))
        assert cur.fetchall() == [("Kept",)]
        cur.execute("SELECT count(*) FROM album_tracks WHERE album_id = %s", (other,))
        assert cur.fetchone() == (1,)
        cur.execute("SELECT imported FROM albums WHERE id = %s", (album,))
        assert cur.fetchone() == (False,)                     # the node's own row stays its own


@pytest.mark.parametrize("group", [RG, None], ids=["grouped", "no_group"])
def test_a_shared_owned_album_with_no_slots_takes_musicbrainzs_tracklist_on_the_shared_tracks(node, group):
    """A friend's share of an owned album: its files' tracks and their
    analysis, the album with its group or none, no tracklist row (its copy's
    tags are none). The album is open to this node's discography, which gives
    it its group and writes MusicBrainz's tracklist on the shared tracks (a
    file's track id is its title and artist by MusicBrainz, as the mint's is);
    their analysis stands, its seals whole."""
    import seed_import
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from desktop import sync_client
    from discography import sync_artist_discography
    from tests.p2p.sealed_records import seal_track
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    aid = str(artist_uuid(ARTIST))
    album = str(album_uuid("Out of My Province", ARTIST))
    tracks = [str(track_uuid(title, ARTIST)) for _, title, _, _ in MUSICBRAINZ]
    model = sync_client.model_uuid("clap")
    share = {
        "artists": [{"id": aid, "name": ARTIST}],
        "albums": [{"id": album, "title": "Out of My Province", "musicbrainz_id": group}],
        "album_artists": [{"album_id": album, "artist_id": aid, "role": "primary"}],
        "tracks": [{"id": t, "title": title} for t, (_, title, _, _) in zip(tracks, MUSICBRAINZ)],
        "track_artists": [{"track_id": t, "artist_id": aid, "role": "primary"} for t in tracks]}
    seed_import.insert_structural(node, share, fold=False)
    with node.cursor() as cur:
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512) "
                    "ON CONFLICT DO NOTHING", (model,))
        seal_track(cur, Ed25519PrivateKey.generate(), tracks[0], model, recording=REC1)
        _bound(cur, aid)
        cur.execute("SELECT imported FROM albums WHERE id = %s", (album,))
        assert cur.fetchone() == (True,)

    run = sync_artist_discography(aid, ARTIST)
    assert run["status"] == "success"
    with node.cursor() as cur:
        cur.execute("SELECT musicbrainz_id::text FROM albums WHERE id = %s", (album,))
        assert cur.fetchone() == (RG,)
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("SELECT track_id::text FROM album_tracks WHERE album_id = %s ORDER BY position", (album,))
        assert [r[0] for r in cur.fetchall()] == tracks
        cur.execute("""SELECT count(*), count(es.signature) FROM embedding_segments es
                         JOIN embeddings e ON e.id = es.embedding_id WHERE e.track_id = %s""", (tracks[0],))
        n, sealed = cur.fetchone()
        assert n == sealed > 0


def test_a_seed_pick_held_as_a_copy_stays_the_seeds_after_its_slots_move_onto_the_files(node):
    """A receiver that holds a copy of a pick: the seed's places land, and
    slots_onto_copies moves them onto the files' tracks (another edition's
    words). They stay the author's (`imported`); the discography run — whose
    own choice here would be the copy's edition of three — writes nothing
    over them, nor once a 0.3.6 settle had cleared the mark."""
    import seed_import
    from canon.occurrence import slots_onto_copies
    from database import SessionLocal
    from discography import sync_artist_discography
    from mb_fakes import Slice as S
    from uuid_utils import track_uuid
    with node.cursor() as cur:
        cur.execute("SELECT release_group, artist_credit FROM mb_release WHERE gid = %s", (R,))
        group, credit = cur.fetchone()
        S(cur).release(R3, "Out of My Province", group, credit,
                       [("Get the Devil Out", 200000, REC1), ("Other Side", 180000, REC2),
                        ("Bonus Demo", 100000, REC3)])
        lib = Library(cur, ARTIST)
        _bound(cur, lib.id)
        album = lib.album("Out of My Province (Deluxe)", [("Get the Devil Out (2020 Mix)", 200.0),
                                                          ("Other Side (2020 Mix)", 180.0),
                                                          ("Bonus Demo", 100.0)])
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (RG, album))
        cur.execute("""UPDATE media_files mf SET recording_mbid = v.rec::uuid
                         FROM tracks t, (VALUES ('Get the Devil Out (2020 Mix)', %s),
                                                ('Other Side (2020 Mix)', %s), ('Bonus Demo', %s)) v(title, rec)
                        WHERE t.id = mf.track_id AND t.title = v.title""", (REC1, REC2, REC3))
        cur.execute("SELECT mf.track_id::text FROM media_files mf JOIN tracks t ON t.id = mf.track_id "
                    "ORDER BY mf.track_number")
        files = [r[0] for r in cur.fetchall()]
    tracks = [str(track_uuid(title, ARTIST)) for _, title, _, _ in MUSICBRAINZ]
    seed_import.insert_structural(node, _bundle(album, tracks, False), whole_picks=True)
    db = SessionLocal()
    try:
        assert slots_onto_copies(db, [album])["slots"] == 2
        db.commit()
    finally:
        db.close()
    with node.cursor() as cur:
        cur.execute("SELECT position, track_id::text, imported FROM album_tracks WHERE album_id = %s "
                    "ORDER BY position", (album,))
        moved = cur.fetchall()
        assert moved == [(1, files[0], True), (2, files[1], True)]

    run = sync_artist_discography(lib.id, ARTIST)
    assert (run["status"], run["picks"]) == ("success", 0)
    with node.cursor() as cur:
        cur.execute("SELECT position, track_id::text, imported FROM album_tracks WHERE album_id = %s "
                    "ORDER BY position", (album,))
        assert cur.fetchall() == moved
        cur.execute("UPDATE album_tracks SET imported = false WHERE album_id = %s", (album,))
    run = sync_artist_discography(lib.id, ARTIST)
    assert (run["status"], run["picks"]) == ("success", 0)
    with node.cursor() as cur:
        cur.execute("SELECT position, track_id::text FROM album_tracks WHERE album_id = %s "
                    "ORDER BY position", (album,))
        assert cur.fetchall() == [(p, t) for p, t, _ in moved]
