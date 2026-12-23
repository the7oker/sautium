"""A rip whose tag artist is MusicBrainz's credit "A with B" in another case
(CANON-WITH-1, B-516, 2026-12-20).

The owner streamed "Train Keeps a Rolling" (MusicBrainz: "Jeff Golub" +
" with " + "Brian Auger") as a phantom on 12-19 and ripped it on 12-20: the
files' tag artist "Jeff Golub With Brian Auger", no album artist, every
length MusicBrainz's to the millisecond. The rip stayed an album of its own —
its files on the compound's tracks, not the phantom's; its album bound to no
group; ten of its eleven files without a recording. Two causes, red on dev
main b1dbeee7:

- the reading split a compound on its joining words in lowercase only
  (canon.content._COLLAB_SEP): "A with B", "A & B", "A and B" and
  "A feat. B" read as A, "A With B" and "A And B" whole;
- the cascade's split of a compound its files name went on to the primary
  member, who owned none of the files (since CANON-SYNC-1 Q10 the split
  moves no track): the compound's album was never bound, and every pass
  split it again.

A node that read the rip so takes it back at its start (db_migrate's
`compound_case_v1`), through the one settle, its listens added to the
phantom tracks' own.

The rip's album and the phantom, keyed by Brian Auger, whose discography
minted it, are one release group: the canon folds the phantom's row into the
rip's (B-519, CANON-COLLAB-ROW-1, discography.fold_group_rows), on a node
fed by slices too, where a split row's album is confirmed by its members'
bindings.

On a real PostgreSQL built from the migrations, MusicBrainz's rows as the
master's dump holds them (mb_fakes.Slice); skipped without a cluster."""

import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import psycopg2.extras  # noqa: E402

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Slice, credit, drain, mbid  # noqa: E402
from tests.test_copy_removal_db import library  # noqa: E402,F401

JEFF = "18b90d6f-3a98-461c-806b-5db290dc9b11"
BRIAN = "6536929c-9bbf-4f99-a5cf-14a574cabea9"
CROSS = "883e4ba4-8ccc-47ed-81df-df51e41792a9"
GROUP = "a1737d32-9479-41db-bcf4-8b5e24038672"
RELEASE = "5d0b0b8e-49a8-4cd4-9b49-3a3e0f8c2b11"
TAG = "Jeff Golub With Brian Auger"
ALBUM = "Train Keeps A Rolling"
FOLDER = "Jazz/Jeff Golub/Jeff Golub With Brian Auger - Train Keeps A Rolling"
# (the release's print and the files' tag, the recording's name, the
# track's length ms, the recording's, its MBID) — the master's, 2026-12-20
TRACKS = (
    ("The Cat", "The Cat", 198013, 198000, "e5a0b62e-07b7-41b8-bebb-15ef746864f2"),
    ("Isola Natale", "Isola Natale", 259880, 259000, "c2f16f50-2664-4fd4-8cbd-f99d0acc42e6"),
    ("Train Keeps A Rolling", "Train Keeps a Rolling", 219413, 219000, "c999c20c-9b5f-482b-b81a-31d0153a6e06"),
    ("I Love The Life I Live", "I Love the Life I Live", 312640, 312000, "3201b021-ffd4-4355-9709-716d20e39b32"),
    ("Pusherman", "Pusherman", 283493, 283000, "28d048f0-72c0-4c05-a242-d17504843f7c"),
    ("How Long", "How Long", 234906, 234000, "99f129dd-1837-4fea-bf0f-d609850264c7"),
    ("J&B", "J & B", 212786, 212000, "1b79f726-bf7c-4d54-9a9d-f8685b5b25f6"),
    ("Happiness Is Just Around The Bend", "Happiness Is Just Around the Bend", 282866, 282000,
     "d52f5b61-43d2-4d67-9e67-aba95a4ba5e6"),
    ("Shepherds Bush Market", "Shepherds Bush Market", 242586, 242000, "9b11d133-1c0b-4495-8c14-4d1ef28514fe"),
    ("Whenever You're Ready", "Whenever You\u2019re Ready", 273866, 273000, "cbd1bd23-e8de-459e-8e2f-0f8a468c1850"),
    ("Walking On The Moon", "Walking on the Moon", 346773, 346000, "cdf3dfda-26cf-4cb8-a613-0b4e90e63f31"),
)
WITH_CROSS = 6


@pytest.fixture
def node(scratch_dsn, monkeypatch, library):  # noqa: F811
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        from desktop.p2p import mb_asks
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"20261219-002203\"') "
                    "ON CONFLICT DO NOTHING", (mb_asks.DUMP_MARKER,))
        cur.execute("TRUNCATE seed_picks, demo_plays, listening_history CASCADE")
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def _cur(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _credit(s: Slice, *members) -> int:
    """members: (mb id, credited name, join phrase), in credit order."""
    cid = next(mb_fakes._ids)
    s.cur.execute("INSERT INTO mb_artist_credit (id, name, artist_count) VALUES (%s, %s, %s)",
                  (cid, "".join(n + j for _, n, j in members), len(members)))
    for pos, (aid, name, join) in enumerate(members):
        s.cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name, join_phrase) "
                      "VALUES (%s, %s, %s, %s, %s)", (cid, pos, aid, name, join))
    return cid


def _catalogue(s: Slice) -> None:
    """MusicBrainz's group, its release and recordings, as the dump holds them."""
    jeff, brian, cross = s.artist(JEFF, "Jeff Golub"), s.artist(BRIAN, "Brian Auger"), \
        s.artist(CROSS, "Christopher Cross")
    duo = _credit(s, (jeff, "Jeff Golub", " with "), (brian, "Brian Auger", ""))
    trio = _credit(s, (jeff, "Jeff Golub", " with "), (brian, "Brian Auger", " feat. "),
                   (cross, "Christopher Cross", ""))
    for n, (_print, name, _ms, rec_ms, rec) in enumerate(TRACKS, 1):
        s.cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, %s, %s, %s)",
                      (next(mb_fakes._ids), rec, name, trio if n == WITH_CROSS else duo, rec_ms))
    s.release(RELEASE, "Train Keeps a Rolling", s.release_group(GROUP, "Train Keeps a Rolling", duo), duo,
              [(p, ms, rec, trio if n == WITH_CROSS else duo)
               for n, (p, _name, ms, _rms, rec) in enumerate(TRACKS, 1)])


def _musicbrainz(mb: FakeMusicBrainz) -> None:
    """The same catalogue as MusicBrainz's web service answers it, for a
    node fed by slices."""
    duo = credit(("Jeff Golub", JEFF, " with "), ("Brian Auger", BRIAN))
    trio = credit(("Jeff Golub", JEFF, " with "), ("Brian Auger", BRIAN, " feat. "),
                  ("Christopher Cross", CROSS))
    for gid, name in ((JEFF, "Jeff Golub"), (BRIAN, "Brian Auger"), (CROSS, "Christopher Cross")):
        mb.artist(gid, name)
    mb.release_group(GROUP, "Train Keeps a Rolling", duo, first_release_date="2013")
    for n, (_print, name, _ms, rec_ms, rec) in enumerate(TRACKS, 1):
        mb.recording(rec, name, rec_ms, trio if n == WITH_CROSS else duo)
    mb.release(RELEASE, "Train Keeps a Rolling", GROUP, duo,
               [{"title": p, "length": ms, "recording": rec, "credit": trio if n == WITH_CROSS else None}
                for n, (p, _name, ms, _rms, rec) in enumerate(TRACKS, 1)])


def _slice_fed(conn, monkeypatch, *unknown) -> FakeMusicBrainz:
    """`node` as a node fed by slices: no dump held, MusicBrainz's answers
    asked of the fake (returned) and drained by the test; the slice pool has
    answered the two artists' names (one artist each) and `unknown`'s (none:
    MusicBrainz names no such artist) — a name no slice answered is left due
    until the pool asks it (mb_slice_queries.unanswered_artists)."""
    import mb_answers
    from desktop.p2p import mb_asks
    from desktop.p2p.mb_slice_queries import name_key
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
        for name, matched in [("Jeff Golub", 1), ("Brian Auger", 1)] + [(n, 0) for n in unknown]:
            cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (%s, %s)",
                        (name_key(name), matched))
    monkeypatch.setattr(mb_answers, "_wakers", {})
    mb = FakeMusicBrainz().install(monkeypatch)
    _musicbrainz(mb)
    return mb


def _artists(cur) -> None:
    """The two artists as the master holds them: each bound to his MBID."""
    from uuid_utils import artist_uuid
    for name, gid in (("Jeff Golub", JEFF), ("Brian Auger", BRIAN)):
        aid = str(artist_uuid(name))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (aid, name))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                    (gid, aid))


def _phantom(by: str = "Brian Auger") -> str:
    """The phantom as the master minted it on 12-04: from Brian Auger's
    discography (its id keyed by him), Jeff Golub's shelf linking it — or
    from `by`'s, the other's shelf linking it."""
    import discography
    from uuid_utils import artist_uuid
    rg = {"rg_mbid": GROUP, "title": "Train Keeps a Rolling", "first_year": 2013}
    mbids = {"Jeff Golub": JEFF, "Brian Auger": BRIAN}
    other = "Jeff Golub" if by == "Brian Auger" else "Brian Auger"
    minter = str(artist_uuid(by))
    album, _ = discography._upsert_phantom_album(minter, by, rg, mbids[by], [GROUP])
    for _ in range(4):
        written = discography._persist_phantom_tracklist(album, minter, by, GROUP)
        if written is not None:
            break
        drain()             # a node fed by slices: MusicBrainz's answer for the release
    assert written
    discography._upsert_phantom_album(str(artist_uuid(other)), other, rg, mbids[other], [GROUP])
    return album


def _scan(numbers, artist=TAG) -> None:
    """The rip's files `numbers` as a scan reads them (no album artist, the
    totals declared)."""
    import scanner
    from config import settings
    root = f"{settings.music_library_path}/{FOLDER}"
    scanner.import_metadata([(root, {
        "file_path": f"{root}/{n:02d}. {TRACKS[n - 1][0]}.flac", "title": TRACKS[n - 1][0],
        "artist": artist, "album_artist": None, "album": ALBUM, "year": 2013,
        "track_number": n, "disc_number": 1, "track_total": len(TRACKS), "disc_total": 1,
        "duration_seconds": round(TRACKS[n - 1][2] / 1000, 2), "file_format": "FLAC",
        "is_lossless": True, "sample_rate": 44100, "bit_depth": 16}) for n in numbers],
        sink=scanner.LOCAL_FILES, stats={})


def _canon(take_arriving: bool) -> dict:
    """The import's canon, as canon.post_import runs it."""
    import database
    from canon import content
    from canon.migrations import normalize_artists
    with database.SessionLocal() as db:
        normalize_artists(db, pass1=True)
        db.commit()
    st = content.canonicalize_pending(take_arriving=take_arriving)
    content.distill_album_residue(dry_run=False, take_arriving=take_arriving)
    return st


def _rip(cur) -> list:
    """Each file of the rip: (number, its track, its recording)."""
    cur.execute("SELECT track_number AS n, track_id::text AS t, recording_mbid::text AS r "
                "FROM media_files ORDER BY 1")
    return [(r["n"], r["t"], r["r"]) for r in cur.fetchall()]


def _slots(cur, album) -> list:
    cur.execute("SELECT position AS n, track_id::text AS t FROM album_tracks WHERE album_id = %s ORDER BY 1",
                (album,))
    return [(r["n"], r["t"]) for r in cur.fetchall()]


def _rip_album(cur) -> dict:
    cur.execute("""SELECT DISTINCT al.id::text AS id, al.title, al.musicbrainz_id::text AS grp,
                          al.mb_match_confidence::text AS conf
                     FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                     JOIN albums al ON al.id = av.album_id""")
    rows = cur.fetchall()
    assert len(rows) == 1
    return dict(rows[0])


def _nothing_on_the_compound(cur, name) -> None:
    """The row the scanner made of the tag's credit (if any) holds no track
    and no album: its page has nothing of the rip's."""
    from uuid_utils import artist_uuid
    cur.execute("""SELECT (SELECT count(*) FROM track_artists WHERE artist_id = %(a)s)
                        + (SELECT count(*) FROM album_artists WHERE artist_id = %(a)s) AS n""",
                {"a": str(artist_uuid(name))})
    assert cur.fetchone()["n"] == 0


def _one_with_the_phantom(cur, slots) -> None:
    """The rip on the phantom's tracks (`slots`, the phantom's as minted),
    its album bound to the group and the group's one row — the phantom's
    folded into it, its slots on the rip's tracks (B-519) —, its files on
    the group's recordings."""
    assert [(n, t) for n, t, _r in _rip(cur)] == slots
    assert [r for _n, _t, r in _rip(cur)] == [t[4] for t in TRACKS]
    got = _rip_album(cur)
    assert (got["grp"], got["conf"], got["title"]) == (GROUP, "overlap_verified", "Train Keeps a Rolling")
    assert _slots(cur, got["id"]) == slots
    cur.execute("SELECT id::text AS id FROM albums WHERE musicbrainz_id = %s", (GROUP,))
    assert [r["id"] for r in cur.fetchall()] == [got["id"]]


@pytest.mark.parametrize("tag", (TAG, "Jeff Golub with Brian Auger", "Jeff Golub And Brian Auger",
                                 "Jeff Golub and Brian Auger", "Jeff Golub & Brian Auger",
                                 "Jeff Golub feat. Brian Auger"))
@pytest.mark.parametrize("order", ("one file then eleven", "eleven at once"))
def test_a_rip_tagged_with_its_credit_in_any_case_is_one_with_the_phantom(node, order, tag):
    """The master's two scans — a folder watcher's of the first file, then
    of all eleven — and one scan of the eleven: either way the rip lands on
    the phantom's tracks, its album on the group, its files on the group's
    recordings, whichever joining word the tag spells in whichever case.
    Red before for "With" and "And": the compound's tracks, no group, one
    recording (the first file's, the track layer's) or none."""
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        slots = _slots(cur, _phantom())
        if order == "one file then eleven":
            _scan([1], tag)
            _canon(take_arriving=False)
            _scan(range(2, 12), tag)
            _canon(take_arriving=False)
        else:
            _scan(range(1, 12), tag)
            _canon(take_arriving=True)
        _one_with_the_phantom(cur, slots)
        _nothing_on_the_compound(cur, tag)


# -- one release group, one row (B-519) ----------------------------------------

def _session(cur, album: str, tracks: list) -> str:
    """An archived listening session started from `album`, `tracks` queued
    from it (a snapshot is written at the archive; one session is live)."""
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id, track_count, ended_at) "
                "VALUES ('album', %s, %s, now()) RETURNING id::text AS id", (album, len(tracks)))
    sid = cur.fetchone()["id"]
    for n, t in enumerate(tracks, 1):
        cur.execute("INSERT INTO session_tracks (session_id, position, track_id, album_id) "
                    "VALUES (%s, %s, %s, %s)", (sid, n, t, album))
    return sid


def _card_counts(cur) -> dict:
    """What the owner made or was given about the albums, counted: listens,
    ratings, genres, descriptions, sessions' origins and slots, covers. A
    fold changes none of them: what the folded row held is the keeper's."""
    cur.execute("""SELECT (SELECT count(*) FROM listening_history) AS listens,
                          (SELECT count(*) FROM albums WHERE user_rating IS NOT NULL) AS ratings,
                          (SELECT count(DISTINCT genre_id) FROM album_genres) AS genres,
                          (SELECT count(*) FROM album_descriptions) AS descriptions,
                          (SELECT count(*) FROM listening_sessions
                            WHERE origin_album_id IS NOT NULL) AS session_origins,
                          (SELECT count(*) FROM session_tracks WHERE album_id IS NOT NULL) AS session_slots,
                          (SELECT count(*) FROM albums WHERE cover_url IS NOT NULL) AS covers""")
    return dict(cur.fetchone())


def _given(cur, album: str) -> None:
    """What a phantom card gathers: a genre, a description, the owner's rating."""
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'jazz fusion') ON CONFLICT DO NOTHING", (mbid(),))
    cur.execute("INSERT INTO album_genres (album_id, genre_id, source, count) "
                "SELECT %s, id, 'mb', 2 FROM genres WHERE name = 'jazz fusion'", (album,))
    cur.execute("INSERT INTO album_descriptions (album_id, source, summary) "
                "VALUES (%s, 'wikipedia', 'Jeff Golub''s 2013 album with Brian Auger.')", (album,))
    cur.execute("UPDATE albums SET user_rating = 4.5 WHERE id = %s", (album,))


def _album_state(cur, album: str) -> dict:
    cur.execute("""SELECT (SELECT array_agg(a.name ORDER BY a.name) FROM album_artists aa
                             JOIN artists a ON a.id = aa.artist_id
                            WHERE aa.album_id = %(a)s AND aa.role = 'primary') AS artists,
                          (SELECT array_agg(g.name ORDER BY g.name) FROM album_genres ag
                             JOIN genres g ON g.id = ag.genre_id WHERE ag.album_id = %(a)s) AS genres,
                          (SELECT array_agg(source ORDER BY source) FROM album_descriptions
                            WHERE album_id = %(a)s) AS descriptions,
                          (SELECT count(*) FROM listening_sessions WHERE origin_album_id = %(a)s) AS sessions,
                          (SELECT count(*) FROM session_tracks WHERE album_id = %(a)s) AS session_slots,
                          (SELECT cover_url FROM albums WHERE id = %(a)s) AS cover_url""", {"a": album})
    return dict(cur.fetchone())


def test_the_phantom_of_the_rips_group_folds_into_the_rip_with_all_it_holds(node):
    """The owner streamed "Train Keeps a Rolling" — a phantom minted from
    Brian Auger's discography, keyed by him, Jeff Golub's shelf linking it —
    and ripped it; the canon binds the rip's album to the group under Jeff
    Golub's key. The two rows are one release group: the rip's row stays
    and takes the phantom's — its slots on the rip's tracks, genre,
    description, the owner's rating, cover and the sessions started from it
    — beside its own sessions; its artists stay its files' (Brian Auger's
    link to the phantom does not land on it: MusicBrainz's credit of the
    album is its album_credits, Brian Auger's page's). Every listen stays on
    its track.
    Neither artist's page lists the group as missing any more, and a second
    pass folds nothing. Red before: two rows, the phantom on both artists'
    New albums shelves."""
    import database
    import discography
    from uuid_utils import album_uuid, artist_uuid
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        phantom = _phantom()
        slots = _slots(cur, phantom)
        _scan(range(1, 12))
        rip = _rip_album(cur)["id"]
        assert rip != phantom
        _given(cur, phantom)
        streamed, played = _session(cur, phantom, [slots[0][1]]), _session(cur, rip, [slots[1][1]])
        for _n, t in slots:
            cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                        "VALUES (%s, '2026-12-19 20:00+00', true, 'sautium')", (t,))
        cur.execute("SELECT track_id::text AS t, count(*) AS n FROM listening_history GROUP BY 1")
        listens = {r["t"]: r["n"] for r in cur.fetchall()}
        cur.execute("SELECT cover_url FROM albums WHERE id = %s", (phantom,))
        cover = cur.fetchone()["cover_url"]
        before = _card_counts(cur)

        _canon(take_arriving=True)

        one = str(album_uuid("Train Keeps a Rolling", "Jeff Golub"))
        assert _rip_album(cur)["id"] == one
        _one_with_the_phantom(cur, slots)
        assert _album_state(cur, one) == {
            "artists": ["Jeff Golub"], "genres": ["jazz fusion"],
            "descriptions": ["wikipedia"], "sessions": 2, "session_slots": 2,
            "cover_url": cover}
        cur.execute("SELECT id::text AS id, origin_album_id::text AS a FROM listening_sessions ORDER BY 1")
        assert {r["id"]: r["a"] for r in cur.fetchall()} == {streamed: one, played: one}
        cur.execute("SELECT track_id::text AS t, count(*) AS n FROM listening_history GROUP BY 1")
        assert {r["t"]: r["n"] for r in cur.fetchall()} == listens
        cur.execute("SELECT user_rating FROM albums WHERE id = %s", (one,))
        assert float(cur.fetchone()["user_rating"]) == 4.5
        assert _card_counts(cur) == before
        for name in ("Jeff Golub", "Brian Auger"):
            assert discography.fetch_new_albums(str(artist_uuid(name))) == []

        _canon(take_arriving=True)
        cur.execute("SELECT id::text AS id FROM albums")
        assert [r["id"] for r in cur.fetchall()] == [one]
        with database.SessionLocal() as db:
            assert discography.fold_group_rows(db)["pairs"] == 0
            db.rollback()


def test_a_split_rows_album_takes_its_groups_title_and_phantom(node):
    """"Jeff Golub & Brian Augur" (a part misspelt) is read whole, its files
    on the compound's tracks; the canon records MusicBrainz's credit as its
    members and binds its album to the group; the album takes the group's
    title and the group's phantom (Brian Auger's mint) folds into it, its
    slots onto the rip's tracks. (A node fed by slices splits no such name:
    MusicBrainz's credit is not it, confirm.credit_premise.)"""
    name = "Jeff Golub & Brian Augur"
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        phantom = _phantom()
        _scan(range(1, 12), name)
        _canon(take_arriving=True)
        got = _rip_album(cur)
        assert (got["grp"], got["conf"], got["title"]) == (GROUP, "overlap_verified", "Train Keeps a Rolling")
        assert [r for _n, _t, r in _rip(cur)] == [t[4] for t in TRACKS]
        assert _slots(cur, got["id"]) == [(n, t) for n, t, _r in _rip(cur)]
        cur.execute("SELECT id::text AS id FROM albums WHERE musicbrainz_id = %s", (GROUP,))
        assert [r["id"] for r in cur.fetchall()] == [got["id"]]
        cur.execute("SELECT 1 FROM albums WHERE id = %s", (phantom,))
        assert cur.fetchone() is None


def test_a_split_rows_album_is_confirmed_by_its_members_bindings_on_a_node_fed_by_slices(node, monkeypatch):
    """On a node fed by slices the editions step holds an album's group to
    MusicBrainz's word, the album's artist's binding first — and the row a
    collaboration's split left holds no MBID of its own (_split_collab
    records its members): its members' bindings are weighed, each for the
    member's row. So the split row's album, bound to the group, takes the
    group's title and the group's phantom folds into it. Red before
    (CANON-WITH-1's review finding 5): no binding to weigh, the tag's title
    kept, and the phantom's row beside it. The state is the split's as a
    node leaves it (MusicBrainz's credit as the compound's members, the
    album bound, the files on their recordings)."""
    from canon import content
    from uuid_utils import artist_uuid
    name = "Jeff Golub & Brian Augur"
    with _cur(node) as cur:
        _slice_fed(node, monkeypatch, name)
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        phantom = _phantom()
        _scan(range(1, 12), name)
        compound = str(artist_uuid(name))
        for member, role in (("Jeff Golub", "primary"), ("Brian Auger", "featured")):
            cur.execute("INSERT INTO artist_members (compound_artist_id, member_artist_id, role) "
                        "VALUES (%s, %s, %s)", (compound, str(artist_uuid(member)), role))
        for n, t in enumerate(TRACKS, 1):
            cur.execute("UPDATE media_files SET recording_mbid = %s WHERE track_number = %s", (t[4], n))
        album = _rip_album(cur)["id"]
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' "
                    "WHERE id = %s", (GROUP, album))
        for _ in range(8):      # the step and MusicBrainz's answers in turn, as the wakes run them
            waiting: set = set()
            st = content.apply_editions(dry_run=False, artist_ids=[compound], waiting=waiting)
            if not waiting:
                break
            drain()
        else:
            raise AssertionError("still waiting")
        assert (st["albums"], st["folded"]) == (1, 1)
        got = _rip_album(cur)
        assert (got["grp"], got["conf"], got["title"]) == (GROUP, "overlap_verified", "Train Keeps a Rolling")
        cur.execute("SELECT id::text AS id FROM albums WHERE musicbrainz_id = %s", (GROUP,))
        assert [r["id"] for r in cur.fetchall()] == [got["id"]]
        cur.execute("SELECT 1 FROM albums WHERE id = %s", (phantom,))
        assert cur.fetchone() is None


OUTSIDE = "The Golub Auger Band"


@pytest.mark.parametrize("shape", ("a member's mint", "a stale credit key", "an artist outside the credit"))
def test_an_owned_album_bound_to_its_group_takes_its_phantom_of_another_key(node, shape):
    """The master's owned albums beside their group's phantom (B-519), each
    met by the editions step's pass over the owned album, whose title is
    already the group's (so it re-keys nothing):
    - a member's mint: the phantom keyed by the member whose discography
      minted it, the album by its artist (Golub; "A Beautiful Dreamer");
    - a stale credit key: the album keyed by a credit it no longer holds,
      the phantom by the credit's head ("Symphonic Space Dream");
    - an artist outside the credit: the album's artist is none of the
      credit's, the phantom keyed by its head ("New Age of Earth": Ashra,
      Ash Ra Tempel).
    The phantom folds into the album, which keeps its id: its slots, a
    listen, a session started from it, its genre, description, the owner's
    rating and its cover go to the album; nothing counted is lost, both
    artists' New albums shelves are empty of it, and a second pass folds
    nothing. Red before: the two rows stayed."""
    import discography
    from canon import content
    from uuid_utils import album_uuid, artist_uuid
    title = "Train Keeps a Rolling"
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        _scan(range(1, 12), "Jeff Golub")
        rip, owner, key = _rip_album(cur)["id"], str(artist_uuid("Jeff Golub")), "Jeff Golub"
        if shape == "a stale credit key":
            key = TAG
        elif shape == "an artist outside the credit":
            owner, key = str(artist_uuid(OUTSIDE)), OUTSIDE
            cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (owner, OUTSIDE))
            cur.execute("UPDATE album_artists SET artist_id = %s WHERE album_id = %s AND role = 'primary'",
                        (owner, rip))
        owned = str(album_uuid(title, key))
        cur.execute("UPDATE albums SET id = %s, title = %s WHERE id = %s", (owned, title, rip))
        # minted before the album was bound: no row of the group held it then
        phantom = _phantom("Brian Auger" if shape == "a member's mint" else "Jeff Golub")
        assert phantom != owned
        slots = dict(_slots(cur, phantom))
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' "
                    "WHERE id = %s", (GROUP, owned))
        _given(cur, phantom)
        _session(cur, phantom, [slots[1]])
        cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                    "VALUES (%s, '2026-12-19 20:00+00', true, 'sautium')", (slots[1],))
        before = _card_counts(cur)

        st = content.apply_editions(dry_run=False, artist_ids=[owner])

        assert (st["folded"], st["albums"]) == (1, 0)                  # no re-key, no rename
        cur.execute("SELECT id::text AS id FROM albums WHERE musicbrainz_id = %s", (GROUP,))
        assert [r["id"] for r in cur.fetchall()] == [owned]
        files = {n: t for n, t, _r in _rip(cur)}
        got = dict(_slots(cur, owned))
        assert sorted(got) == sorted(slots)
        assert all(t in (slots[n], files[n]) for n, t in got.items())
        assert _card_counts(cur) == before
        cur.execute("SELECT origin_album_id::text AS a FROM listening_sessions")
        assert [r["a"] for r in cur.fetchall()] == [owned]
        for name in ("Jeff Golub", "Brian Auger"):
            assert discography.fetch_new_albums(str(artist_uuid(name))) == []
        assert content.apply_editions(dry_run=False, artist_ids=[owner])["folded"] == 0


def test_a_name_musicbrainz_registers_whole_stays_whole_in_any_case(node):
    """"Belle And Sebastian" is MusicBrainz's band "Belle and Sebastian",
    never its first part "Belle", though "Belle" and "Sebastian" are artists
    too: the reading asks the whole name first (canon.match.match_whole_gids,
    &↔and and any case) and splits only a name MusicBrainz does not register.
    compound_case_v1 asks its copy, and the one settle moves nothing."""
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Belle", "Sebastian", "Belle and Sebastian"):
            s.artist(mbid(), name)
        import scanner
        from config import settings
        root = f"{settings.music_library_path}/Belle And Sebastian/Tigermilk"
        scanner.import_metadata([(root, {
            "file_path": f"{root}/01. The State I Am In.flac", "title": "The State I Am In",
            "artist": "Belle And Sebastian", "album_artist": None, "album": "Tigermilk",
            "track_number": 1, "disc_number": 1, "duration_seconds": 295.0, "file_format": "FLAC",
            "is_lossless": True, "sample_rate": 44100, "bit_depth": 16})], sink=scanner.LOCAL_FILES, stats={})
        whole = [str(track_uuid("The State I Am In", "Belle and Sebastian"))]
        assert [t for _n, t, _r in _rip(cur)] == whole
        st = _start(node)
        assert (st["names"], st["asked"], st["moved"]) == (1, 1, 0)
        assert [t for _n, t, _r in _rip(cur)] == whole


def _scan_song(folder: str, artist: str, title: str, n: int = 1) -> None:
    import scanner
    from config import settings
    root = f"{settings.music_library_path}/{folder}"
    scanner.import_metadata([(root, {
        "file_path": f"{root}/{n:02d}. {title}.flac", "title": title, "artist": artist,
        "album_artist": None, "album": folder.rsplit("/", 1)[-1], "track_number": n, "disc_number": 1,
        "duration_seconds": 240.0, "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100,
        "bit_depth": 16})], sink=scanner.LOCAL_FILES, stats={})


def _track_of(cur, title: str) -> str:
    cur.execute("SELECT track_id::text AS t FROM media_files WHERE raw_track_name = %s", (title,))
    return cur.fetchone()["t"]


def _and_amp_only(name: str) -> list:
    """The joiner spellings as they were before 2026-12-20: & and "and"."""
    n = " ".join(name.split())
    out = [n]
    for v in (re.sub(r"\s+&\s+", " and ", n), re.sub(r"\s+and\s+", " & ", n, flags=re.IGNORECASE)):
        if v not in out:
            out.append(v)
    return out


def test_a_band_musicbrainz_spells_with_a_plus_is_kept_whole_and_taken_back_at_the_start(node, monkeypatch):
    """"Florence + the Machine" is MusicBrainz's band; "Florence" and "The
    Machine" are artists too. A tag "Florence And The Machine" (split since
    the joining words are read in any case) or "Florence & The Machine" is
    the band, never "Florence": "+" is one more spelling of the joining word
    of a name MusicBrainz registers whole (joiner_spellings). A
    node that read "Florence & The Machine" as "Florence" before takes its
    file back at compound_case_v1, through the one settle; a second start
    moves nothing."""
    from canon import match
    from desktop.p2p import mb_slice_queries
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Florence", "The Machine", "Florence + the Machine"):
            s.artist(mbid(), name)
        with monkeypatch.context() as m:
            m.setattr(match, "joiner_spellings", _and_amp_only)
            m.setattr(mb_slice_queries, "joiner_spellings", _and_amp_only)
            _scan_song("Florence & The Machine/Lungs", "Florence & The Machine", "Dog Days Are Over")
        assert _track_of(cur, "Dog Days Are Over") == str(track_uuid("Dog Days Are Over", "Florence"))
        _scan_song("Florence And The Machine/Ceremonials", "Florence And The Machine", "Shake It Out")
        assert _track_of(cur, "Shake It Out") == str(track_uuid("Shake It Out", "Florence + the Machine"))

        st = _start(node)
        assert (st["names"], st["asked"], st["moved"]) == (2, 2, 1)
        assert _track_of(cur, "Dog Days Are Over") == str(track_uuid("Dog Days Are Over", "Florence + the Machine"))
        assert _start(node)["moved"] == 0


def test_a_plus_name_s_joining_word_respelt_is_probed_by_name_alone(node):
    """"+" spells a joining word, so "Robert Plant + Alison Krauss" is also
    probed as "Robert Plant and Alison Krauss" — which MusicBrainz keeps as
    an alias of Alison Krauss: a credit redirected onto a member, not the
    head. A respelling is probed by NAME alone, in the reading, the phantom
    canon's candidates and its premise; an alias of the name's own spelling
    still reads ("Matt Berry + The Maypoles", an alias of Matt Berry), as
    before "+" was a joining word. Red before: each took Alison Krauss by
    the respelling. (With "Raising Sand" in her discography the loose
    channel still takes her by the alias's trigram and the album, as before
    this slice: "+" is no joining word of a compound's parts.)"""
    from canon import confirm
    from canon.match import phantom_candidate_gids
    from uuid_utils import track_uuid
    krauss, berry = mbid(), mbid()
    plus = "Robert Plant + Alison Krauss"
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        s.artist(mbid(), "Robert Plant")
        s.artist(krauss, "Alison Krauss", aliases=("Robert Plant and Alison Krauss",))
        s.artist(berry, "Matt Berry", aliases=("Matt Berry + The Maypoles",))
        assert krauss not in phantom_candidate_gids(plus)
        assert not confirm.phantom_premise(plus, {"name": "Alison Krauss", "aliases": [
            {"name": "Robert Plant and Alison Krauss"}]})
        assert berry in phantom_candidate_gids("Matt Berry + The Maypoles")
        _scan_song("Robert Plant + Alison Krauss/Raising Sand", plus, "Rich Woman")
        assert _track_of(cur, "Rich Woman") == str(track_uuid("Rich Woman", plus))
        _scan_song("Matt Berry + The Maypoles/Phantom Birds", "Matt Berry + The Maypoles", "Like Splinters")
        assert _track_of(cur, "Like Splinters") == str(track_uuid("Like Splinters", "Matt Berry"))


def test_a_slice_node_confirms_a_band_by_every_spelling_the_reading_probes(node):
    """The reading probes a name's joining word respelt in MusicBrainz's
    punctuation too ("Booker T. and the M.G.'s" as "Booker T. & the
    M.G.’s"), and the slice server serves that row; the premise a node fed by
    slices holds the reading's candidates to accepts the same spellings, or
    such a band is read one way on a dump node and another on a slice node.
    Red before: the premise took the joiners of the name and its MusicBrainz
    punctuation, never both at once."""
    from canon import confirm
    assert confirm.phantom_premise("Booker T. and the M.G.'s", {"name": "Booker T. & the M.G.\u2019s",
                                                                "aliases": []})
    assert not confirm.phantom_premise("Booker T. and the M.G.'s", {"name": "Booker T. Jones", "aliases": [
        {"name": "Booker T. and the M.G.'s"}]})


def test_the_server_probes_every_spelling_the_reading_does():
    """The slice server and the requester's canon spell a name by one copy
    (mb_slice_queries.joiner_spellings): the joining word in any of its
    three spellings, whatever its case, and the server's probes hold every
    spelling the reading, the phantom canon and the whole-name guard probe —
    the joiners of the name in MusicBrainz's punctuation too, for a spelling
    the server never matched would be a hole in the slice."""
    from canon.match import _own_spellings
    from desktop.p2p.mb_slice_queries import joiner_spellings, mb_spelling, name_spellings
    assert joiner_spellings("Florence And  The Machine") == [
        "Florence And The Machine", "Florence & The Machine", "Florence + The Machine"]
    assert joiner_spellings("Mike + The Mechanics") == [
        "Mike + The Mechanics", "Mike and The Mechanics", "Mike & The Mechanics"]
    assert joiner_spellings("Lab`s Cloud") == ["Lab`s Cloud"]
    for name in ("Guns N' Roses and Friends", "Florence And The Machine", "Mike + The Mechanics",
                 " Simon  &  Garfunkel ", "Lab`s Cloud", "Aphrodite´s Child", "Дельфіни\u0306 & Хвиля"):
        served = set(name_spellings(name))
        assert set(joiner_spellings(name)) | set(_own_spellings(name)) <= served
        assert set(joiner_spellings(mb_spelling(name))) <= served
    assert "Guns N\u2019 Roses & Friends" in name_spellings("Guns N' Roses and Friends")


# -- a compound the reading keeps whole and the content splits ------------------

def test_a_compound_its_files_name_is_bound_by_its_own_plan_once(node):
    """"Jeff Golub & Brian Augur" (a part misspelt) is no name the reading
    splits — "Brian Augur" is no artist — so the files stay on the compound;
    its recordings carry MusicBrainz's credit of the two, so the cascade
    records the members. The compound's album then takes the group its plan
    verified and its files the recordings; the MBIDs stay the members'; a
    second pass splits nothing. Red before: the pass went on to Jeff Golub,
    who owned none of the files, the album took no group, and every pass
    split the compound again."""
    from uuid_utils import artist_uuid
    name = "Jeff Golub & Brian Augur"
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        _scan(range(1, 12), name)
        st = _canon(take_arriving=True)
        assert st["split"] == 1
        got = _rip_album(cur)
        assert (got["grp"], got["conf"]) == (GROUP, "overlap_verified")
        assert [r for _n, _t, r in _rip(cur)] == [t[4] for t in TRACKS]
        compound = str(artist_uuid(name))
        cur.execute("SELECT count(*) AS n FROM track_artists WHERE artist_id = %s AND role = 'primary'",
                    (compound,))
        assert cur.fetchone()["n"] == len(TRACKS)
        cur.execute("SELECT mbid::text AS m, artist_id::text AS a FROM artist_mbids ORDER BY 1")
        assert [(r["m"], r["a"]) for r in cur.fetchall()] == [
            (JEFF, str(artist_uuid("Jeff Golub"))), (BRIAN, str(artist_uuid("Brian Auger")))]
        cur.execute("SELECT last_mb_sync IS NOT NULL AS stamped FROM artists WHERE id = %s", (compound,))
        assert cur.fetchone()["stamped"]
        assert _canon(take_arriving=True)["split"] == 0


def test_a_split_row_takes_no_member_s_mbid_by_name_and_its_loose_tracks_are_asked_by_the_member(node):
    """A collaboration the split recorded is never given a member's MBID by
    the name tier, though MusicBrainz holds its name as an alias of that
    member (a credit's redirect); its loose residue, bound under a member's
    MBID, is asked of MusicBrainz by that member's name, never the row's
    (on a node fed by slices the row's name would refute the pair for good).
    Both reachable since the pass applies a split row's own plan."""
    from canon import content
    from uuid_utils import artist_uuid
    name = "Jeff Golub & Brian Augur"
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        _scan(range(1, 12), name)
        _canon(take_arriving=True)
        compound = str(artist_uuid(name))
        # an MB artist no row here holds, whose alias is the row's name
        Slice(cur.connection.cursor()).artist(mbid(), "Golub Augur Duo", aliases=(name,))
        assert content.assign_name_exact([compound]) == 0
        cur.execute("SELECT count(*) AS n FROM artist_mbids WHERE artist_id = %s", (compound,))
        assert cur.fetchone()["n"] == 0
        members = [("Jeff Golub", JEFF), ("Brian Auger", BRIAN)]
        plan = {"albums": [], "lifts": [], "artist_mbids": [JEFF], "loose": {"artist_mbid": JEFF, "hits": []}}
        assert content._split_collab(compound, name, members, plan)["loose"] == {
            "artist_mbid": JEFF, "hits": [], "name": "Jeff Golub"}
        assert content._split_collab(compound, name, members, {**plan, "loose": {
            "artist_mbid": CROSS, "hits": []}})["loose"] is None


# -- a node that read the rip before: compound_case_v1 ---------------------------

def _as_0_3_14_read_it(cur, monkeypatch) -> None:
    """The master's state on 12-20: the reading split on lowercase joining
    words only; the watcher's first scan and its canon (the track layer bound
    the first file); the eleven, and the pass that split the compound and
    went on to Jeff Golub — its facts written, nothing applied."""
    from canon import content
    from uuid_utils import artist_uuid
    with monkeypatch.context() as m:
        m.setattr(content, "_COLLAB_RE", re.compile(content._COLLAB_SEP))
        _scan([1])
        _canon(take_arriving=False)
        _scan(range(2, 12))
        compound = str(artist_uuid(TAG))
        plan = content.resolve_artist(compound, TAG, take_arriving=False)
        members = content._collab_members(compound, TAG, plan)
        assert [m[0] for m in members] == ["Jeff Golub", "Brian Auger"]
        content._split_collab(compound, TAG, members, plan)


def _counts(cur) -> dict:
    cur.execute("""SELECT (SELECT count(*) FROM listening_history) AS listens,
                          (SELECT count(*) FROM audio_features) AS features,
                          (SELECT count(*) FROM analysis_sources) AS sources,
                          (SELECT count(*) FROM track_mbids) AS bindings""")
    return dict(cur.fetchone())


def _start(conn) -> dict:
    """compound_case_v1 as a start runs it."""
    import db_migrate
    return db_migrate._replay_compound_case(conn)


@pytest.mark.parametrize("analysed", ("the rip", "both", "the stream alone"))
def test_a_node_that_read_the_rip_whole_takes_it_at_its_start_with_every_listen(node, monkeypatch, analysed):
    """The master's 49 listens of the rip and the stream's of the phantom:
    compound_case_v1 settles the rip's copy through the one settle — each
    file to the track its identity names, the phantom's — and the next
    canon pass binds the album to the group. The listens add up on the
    phantom's tracks, the rip's analysis and binding go with its tracks;
    nothing is lost.
    Where the stream's full demo play was analysed too, a track keeps one
    record of a kind, the better material's — the rip's own file over a
    lossy stream (canon.identity._merge_analysis), as when a scan lands a
    rip on a phantom's track. Where only the stream's was (the master: the
    rip not analysed yet), it stays, pending for the owned file by the
    passes' one rule (provenance.pending_sql), whose record replaces it.
    A second start moves nothing. The canon pass after it re-keys the rip's
    album and folds the phantom's row into it, with the sessions started from
    either (B-519; before, a re-key left the rip's sessions with no origin)."""
    from provenance import pending_sql
    from uuid_utils import album_uuid
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        album = _phantom()
        _as_0_3_14_read_it(cur, monkeypatch)
        rip = _rip(cur)
        slots = dict(_slots(cur, album))
        assert all(t != slots[n] for n, t, _r in rip)               # the compound's tracks
        assert [r for _n, _t, r in rip] == [TRACKS[0][4]] + [None] * 10
        assert _rip_album(cur)["grp"] is None
        # the stream's listens on the phantom's tracks, the rip's on its own;
        # its first file bound
        for n, t in slots.items():
            cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                        "VALUES (%s, '2026-12-19 20:00+00', true, 'sautium')", (t,))
        for i in range(49):
            n, t, _r = rip[i % len(rip)]
            cur.execute("INSERT INTO listening_history (track_id, media_file_id, started_at, completed, source) "
                        "SELECT %s, id, '2026-12-20 10:00+00'::timestamptz + %s * interval '5 min', true, "
                        "'sautium' FROM media_files WHERE track_number = %s", (t, i, n))
        if analysed != "the stream alone":
            cur.execute("""INSERT INTO analysis_sources (track_id, media_file_id, chromaprint, duration_seconds)
                           SELECT track_id, id, 'AQAA' || track_number, duration_seconds FROM media_files""")
            cur.execute("""INSERT INTO audio_features (track_id, bpm, analysis_source_id)
                           SELECT s.track_id, 100 + mf.track_number, s.id FROM analysis_sources s
                             JOIN media_files mf ON mf.id = s.media_file_id""")
        streamed = {"the rip": {}, "both": {n: t for n, t in slots.items() if n <= 3},
                    "the stream alone": slots}[analysed]
        if streamed:
            cur.execute("INSERT INTO stream_providers (id, name, lossless) VALUES ('demo', 'Demo', false) "
                        "ON CONFLICT DO NOTHING")
        for n, t in streamed.items():
            cur.execute("""WITH s AS (INSERT INTO analysis_sources (track_id, provider_id, chromaprint,
                                                                    duration_seconds, is_lossless)
                                      VALUES (%s, 'demo', %s, 200, false) RETURNING id)
                           INSERT INTO audio_features (track_id, bpm, analysis_source_id)
                           SELECT %s, %s, id FROM s""", (t, f"AQAB{n}", t, 50 + n))
        cur.execute("SELECT t.id::text AS t, count(h.id) AS n FROM tracks t "
                    "LEFT JOIN listening_history h ON h.track_id = t.id GROUP BY 1")
        before_by_track = {r["t"]: r["n"] for r in cur.fetchall()}
        before = _counts(cur)
        assert before["listens"] == 60 and before["bindings"] == 1
        assert _rip_album(cur)["id"] == str(album_uuid(ALBUM, TAG))
        # the stream's session, started from the phantom, and the rip's,
        # started from its album: every one of the 60 listens is of a track
        # one of them queued from its card
        sessions = [_session(cur, album, [slots[n] for n in sorted(slots)]),
                    _session(cur, _rip_album(cur)["id"], [t for _n, t, _r in rip])]
        _given(cur, album)
        cards = _card_counts(cur)

        st = _start(node)
        assert (st["names"], st["asked"], st["moved"]) == (1, 1, len(TRACKS))
        after = _counts(cur)
        assert after == {**before, "features": len(TRACKS)}           # one record a kind a track
        cur.execute(f"""SELECT at.position AS n, af.bpm,
                               {pending_sql("audio_features", "af", "s", "mf", "false")} AS pending
                          FROM audio_features af
                          JOIN album_tracks at ON at.track_id = af.track_id AND at.album_id = %s
                          JOIN media_files mf ON mf.track_id = af.track_id
                          LEFT JOIN analysis_sources s ON s.id = af.analysis_source_id
                         ORDER BY 1""", (album,))
        own = analysed != "the stream alone"
        assert [(r["n"], r["bpm"], r["pending"]) for r in cur.fetchall()] == [
            (n, 100 + n, False) if own else (n, 50 + n, True) for n in slots]
        # every listen on the phantom's track at the file's place: the
        # stream's one and the rip's own, added up
        cur.execute("SELECT track_id::text AS t, count(*) AS n FROM listening_history GROUP BY 1")
        by_track = {r["t"]: r["n"] for r in cur.fetchall()}
        assert by_track == {slots[n]: before_by_track[slots[n]] + before_by_track[t] for n, t, _r in rip}
        cur.execute("SELECT DISTINCT track_id::text AS t FROM audio_features ORDER BY 1")
        assert [r["t"] for r in cur.fetchall()] == sorted(slots.values())
        assert [(n, t) for n, t, _r in _rip(cur)] == sorted(slots.items())
        # the album's credit followed its files; the compound names no file
        cur.execute("""SELECT a.name FROM album_artists aa JOIN artists a ON a.id = aa.artist_id
                        WHERE aa.album_id = %s AND aa.role = 'primary'""", (_rip_album(cur)["id"],))
        assert [r["name"] for r in cur.fetchall()] == ["Jeff Golub"]
        _nothing_on_the_compound(cur, TAG)
        assert _start(node)["moved"] == 0                                # a second start: nothing

        _canon(take_arriving=False)                                  # the pass the moves woke
        _one_with_the_phantom(cur, sorted(slots.items()))
        assert _counts(cur) == {**after, "bindings": len(TRACKS)}
        # the rip's album re-keyed under its group's title and its artist,
        # the phantom's row folded into it: one album, the sessions started
        # from either row started from it (B-519)
        one = _rip_album(cur)["id"]
        assert one == str(album_uuid("Train Keeps a Rolling", "Jeff Golub"))
        cur.execute("SELECT id::text AS id FROM albums ORDER BY 1")
        assert [r["id"] for r in cur.fetchall()] == [one]
        cur.execute("SELECT origin_album_id::text AS a FROM listening_sessions WHERE id = ANY(%s::uuid[])",
                    (sessions,))
        assert [r["a"] for r in cur.fetchall()] == [one, one]
        cur.execute("SELECT DISTINCT album_id::text AS a FROM session_tracks")
        assert [r["a"] for r in cur.fetchall()] == [one]
        cur.execute("""SELECT count(*) AS n FROM listening_history h
                        WHERE EXISTS (SELECT 1 FROM session_tracks st
                                        JOIN listening_sessions s ON s.id = st.session_id
                                       WHERE st.track_id = h.track_id AND st.album_id = %(a)s
                                         AND s.origin_album_id = %(a)s)""", {"a": one})
        assert cur.fetchone()["n"] == 60
        assert _card_counts(cur) == cards
        assert _start(node)["moved"] == 0


# -- a run of parts MusicBrainz registers whole (CANON-WITH-2) -------------------
#
# The release rehearsal on a copy of the master's data (2026-12-21): a file
# tagged "Flowers And Sea Creatures & Da" (ID3v1 cuts at 30 characters) was
# read by 0.3.14 as the band "Flowers and Sea Creatures" (Montréal) and its
# row bound to it; compound_case_v1 read it as "Flowers" — "Flowers", "Sea
# Creatures" and "Da" are each MusicBrainz's names, and the parts were cut at
# every separator at once — and the settle handed the band's MBID on to the
# generic "Flowers" row. Lowercase "and" had the same flaw before CANON-WITH-1.

BAND = mbid()


def _flowers(cur, band: str = "Flowers and Sea Creatures") -> dict:
    """MusicBrainz's band and the three names its tag's words are too."""
    s = Slice(cur.connection.cursor())
    gids = {band: BAND}
    s.artist(BAND, band)
    for name in ("Flowers", "Sea Creatures", "Da"):
        gids[name] = mbid()
        s.artist(gids[name], name)
    return gids


def _bound(cur) -> list:
    cur.execute("""SELECT am.mbid::text AS m, a.name FROM artist_mbids am
                     JOIN artists a ON a.id = am.artist_id ORDER BY 2""")
    return [(r["name"], r["m"]) for r in cur.fetchall()]


def _bind(cur, name: str, gid: str) -> None:
    from uuid_utils import artist_uuid
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                (gid, str(artist_uuid(name))))


@pytest.mark.parametrize("tag, band, parts", (
    ("Flowers And Sea Creatures & Da", "Flowers and Sea Creatures", ("Flowers And Sea Creatures", "Da")),
    ("Flowers and Sea Creatures & Da", "Flowers and Sea Creatures", ("Flowers and Sea Creatures", "Da")),
    ("Flowers & Sea Creatures with Da", "Flowers + Sea Creatures", ("Flowers & Sea Creatures", "Da")),
    ("Da & Flowers and Sea Creatures", "Flowers and Sea Creatures", ("Da", "Flowers and Sea Creatures")),
))
def test_a_run_of_parts_musicbrainz_registers_whole_is_one_part(node, tag, band, parts):
    """A run of a compound's parts that MusicBrainz registers whole is one
    part — by name, its joining word spelt "&", "and" or "+" in any case, as
    the whole is compared — though each of its words is an artist too: the
    tag "Flowers And Sea Creatures & Da" is the band and "Da", never
    "Flowers", "Sea Creatures" and "Da"; the band MusicBrainz spells with "+"
    is one part of "Flowers & Sea Creatures with Da"; a run after the head
    is one part too. The file goes to its head's track. Red before: the parts were
    cut at every separator, in title case since CANON-WITH-1 and in
    lowercase before it."""
    from canon.content import name_parts
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        gids = _flowers(cur, band)
        got = name_parts(tag)
        assert [p for p, _g in got] == list(parts)
        assert [g for _p, g in got] == [[BAND] if p != "Da" else [gids["Da"]] for p in parts]
        _scan_song("Flowers/Wake", tag, "Wake")
        head = "Da" if parts[0] == "Da" else band
        assert _track_of(cur, "Wake") == str(track_uuid("Wake", head))


def test_the_longest_run_musicbrainz_registers_from_each_part_is_the_part(node):
    """Read from the head, the longest run MusicBrainz registers whole is
    the part: "Peter, Paul And Mary & Doc Watson" is the trio and Doc
    Watson, though "Peter, Paul" and "Paul and Mary" are names too."""
    from canon.content import name_parts
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        gids = {}
        for name in ("Peter", "Paul", "Mary", "Doc Watson", "Peter, Paul and Mary", "Peter, Paul",
                     "Paul and Mary"):
            gids[name] = mbid()
            s.artist(gids[name], name)
        assert name_parts("Peter, Paul And Mary & Doc Watson") == [
            ("Peter, Paul And Mary", [gids["Peter, Paul and Mary"]]), ("Doc Watson", [gids["Doc Watson"]])]
        assert name_parts("Peter & Paul and Mary") == [
            ("Peter", [gids["Peter"]]), ("Paul and Mary", [gids["Paul and Mary"]])]


def test_a_band_read_whole_by_0_3_14_stays_whole_at_the_start_with_its_binding(node, monkeypatch):
    """The rehearsal's file: 0.3.14 read "Flowers And Sea Creatures & Da" as
    the band (its "And" no separator then) and the canon bound the band's
    row. compound_case_v1 asks its copy and moves nothing; the band keeps
    its MBID, "Flowers" takes none. Red before: the file went to "Flowers"
    and the band's MBID with it."""
    from canon import content
    tag = "Flowers And Sea Creatures & Da"
    with _cur(node) as cur:
        gids = _flowers(cur)
        with monkeypatch.context() as m:
            m.setattr(content, "_COLLAB_RE", re.compile(content._COLLAB_SEP))
            _scan_song("Flowers And Sea Creatures/Wake", tag, "Wake")
        _bind(cur, "Flowers and Sea Creatures", BAND)
        st = _start(node)
        assert (st["names"], st["asked"], st.get("moved")) == (1, 1, 0)
        assert _bound(cur) == [("Flowers and Sea Creatures", BAND)]
        assert gids["Flowers"] not in [g for _n, g in _bound(cur)]


def test_a_name_read_by_its_first_word_is_taken_back_at_the_start(node):
    """"Flowers and Sea Creatures & Da", read as "Flowers" while MusicBrainz
    held no band of that name: once it does, compound_case_v1 settles the
    copy onto the band's track — and "Flowers"'s own MBID stays his, for
    the band is not named "Flowers" (the hand-on below). Red before: the
    step did not ask the copy (its joining words lowercase), and the
    reading cut the band at every separator."""
    from uuid_utils import track_uuid
    tag = "Flowers and Sea Creatures & Da"
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        flowers = mbid()
        for gid, name in ((flowers, "Flowers"), (mbid(), "Sea Creatures"), (mbid(), "Da")):
            s.artist(gid, name)
        _scan_song("Flowers and Sea Creatures/Wake", tag, "Wake")
        assert _track_of(cur, "Wake") == str(track_uuid("Wake", "Flowers"))
        _bind(cur, "Flowers", flowers)
        s.artist(BAND, "Flowers and Sea Creatures")
        st = _start(node)
        assert (st["names"], st["asked"], st.get("moved")) == (1, 1, 1)
        assert _track_of(cur, "Wake") == str(track_uuid("Wake", "Flowers and Sea Creatures"))
        assert _bound(cur) == [("Flowers", flowers)]
        assert _start(node)["moved"] == 0


def test_an_mbid_goes_with_the_files_only_to_a_row_its_artist_is_named_by(node):
    """A binding names an artist: an artist row every file left for one
    other row hands its MBID on only where MusicBrainz names that artist by
    the row's name — its name, or an alias. A row read in an older spelling
    ("Flowers & Sea Creatures", the band's "&" before its "and" was read)
    hands the band's MBID to "Flowers and Sea Creatures"; a file the owner
    re-tags "Flowers" leaves the band's MBID where it is. Red before: the
    band's MBID went to "Flowers"."""
    import database
    from canon import occurrence
    from uuid_utils import artist_uuid, track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        flowers = mbid()
        s.artist(flowers, "Flowers")
        _scan_song("Flowers & Sea Creatures/Wake", "Flowers & Sea Creatures", "Wake")
        assert _track_of(cur, "Wake") == str(track_uuid("Wake", "Flowers & Sea Creatures"))
        s.artist(BAND, "Flowers and Sea Creatures", aliases=("Flowers n Sea Creatures",))
        _bind(cur, "Flowers & Sea Creatures", BAND)

        def settle():
            with database.SessionLocal() as db:
                st = occurrence.settle_copies(db, complete=True)
                db.commit()
            return st

        assert settle()["moved"] == 1
        assert _track_of(cur, "Wake") == str(track_uuid("Wake", "Flowers and Sea Creatures"))
        assert _bound(cur) == [("Flowers and Sea Creatures", BAND)]

        cur.execute("UPDATE media_files SET raw_artist = 'Flowers'")
        assert settle()["moved"] == 1
        assert _track_of(cur, "Wake") == str(track_uuid("Wake", "Flowers"))
        assert _bound(cur) == [("Flowers and Sea Creatures", BAND)]

        # an alias names the artist as its name does, where the row's name
        # is no compound: a compound's alias is a collaboration MusicBrainz
        # redirects onto a member, as the reading reads it
        alias, duo = str(artist_uuid("Flowers n Sea Creatures")), str(artist_uuid("Flowers n Sea Creatures & Da"))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Flowers n Sea Creatures'), "
                    "(%s, 'Flowers n Sea Creatures & Da')", (alias, duo))
        cur.execute("INSERT INTO mb_artist_alias (id, artist, name, sort_name) "
                    "SELECT %s, id, 'Flowers n Sea Creatures & Da', 'Flowers n Sea Creatures & Da' "
                    "FROM mb_artist WHERE gid = %s", (next(mb_fakes._ids), BAND))
        with database.SessionLocal() as db:
            occurrence._hand_on_facts(db, {str(artist_uuid("Flowers and Sea Creatures")): {alias}})
            occurrence._hand_on_facts(db, {alias: {duo}})
            db.commit()
        assert _bound(cur) == [("Flowers n Sea Creatures", BAND)]


@pytest.mark.parametrize("fed", ("the dump", "slices"))
def test_a_run_reads_one_way_on_a_node_with_the_dump_and_on_one_fed_by_slices(node, monkeypatch, fed):
    """"Flowers & Sea Creatures with Da", the band MusicBrainz spells
    "Flowers + Sea Creatures": a node with the dump reads its run by the
    slice's rows, a node fed by slices by MusicBrainz's answers too (the
    slice nominates, the answers decide: confirm.part_premise holds a run
    to its name, as it was nominated) — both read the band. Red before: the
    parts were cut at every separator ("Flowers"), and a node fed by slices
    confirmed a part by its own spelling alone."""
    import database
    import mb_answers
    from canon import occurrence
    from desktop.p2p import mb_asks
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        gids = _flowers(cur, "Flowers + Sea Creatures")
        if fed == "slices":
            cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
            monkeypatch.setattr(mb_answers, "_wakers", {})
            mb = FakeMusicBrainz().install(monkeypatch)
            for name, gid in gids.items():
                mb.artist(gid, name)
        _scan_song("Flowers/Wake", "Flowers & Sea Creatures with Da", "Wake")
        for _ in range(6):
            with database.SessionLocal() as db:
                occurrence.settle_copies(db, complete=True)
                db.commit()
            if not drain():
                break
        assert _track_of(cur, "Wake") == str(track_uuid("Wake", "Flowers + Sea Creatures"))


def test_a_slice_node_confirms_a_run_as_the_name_path_nominates_it(node):
    """A node fed by slices holds a compound's parts to MusicBrainz's
    answers (confirm.part_premise): a run of parts is nominated by name, its
    joining word in any spelling, so its answer confirms it so — "Flowers &
    Sea Creatures" is the band MusicBrainz names "Flowers + Sea Creatures" —
    and never by an alias, as the whole is never (a collaboration's alias is
    a credit's redirect onto a member); a plain part by its name or an
    alias, as before. Red before: the premise took the part's own spelling alone, and
    the run read one way on a dump node and another on a slice node."""
    from canon import confirm
    assert confirm.part_premise("Flowers & Sea Creatures", {"name": "Flowers + Sea Creatures", "aliases": []})
    assert not confirm.part_premise("Flowers & Sea Creatures", {"name": "Flowers", "aliases": [
        {"name": "Flowers and Sea Creatures"}]})
    assert not confirm.part_premise("Flowers & Sea Creatures", {"name": "Flowers", "aliases": [
        {"name": "Flowers & Sea Creatures"}]})
    assert confirm.part_premise("Da", {"name": "Dee", "aliases": [{"name": "da"}]})


# -- a track's featured credits after the re-read (CANON-WITH-3) -----------------
#
# The release rehearsal on a copy of the master's data (2026-12-21):
# compound_case_v1 moved the files of "Michael & Levan & Stiven Rivic" from
# "Michael" to "Michael & Levan", and the credits read "Michael & Levan ;
# Levan [featured] ; Stiven Rivic [featured]": the move rewrote the primary
# alone, and the old track's other rows — written by a cut before today's
# reading — came along with its rename. A track's featured row goes where
# today's reading of its files contradicts it on MusicBrainz's evidence and
# MusicBrainz's credit of no slot on it names it (CANON-WITH-4, below: until
# then every row no reading named went) — of the rows with no source: whom a
# file names is credits.derive_featured's (since 2026-12-23,
# tests/test_featured_credits_db.py), and the settles here run it.

def _credits(cur, title: str) -> tuple:
    """The primary and the featured credits of the track the file titled
    `title` is on, each by name."""
    cur.execute("""SELECT ta.role::text AS role, a.name FROM track_artists ta
                     JOIN artists a ON a.id = ta.artist_id
                    WHERE ta.track_id = (SELECT track_id FROM media_files WHERE raw_track_name = %s LIMIT 1)
                    ORDER BY a.name""", (title,))
    rows = cur.fetchall()
    return ([r["name"] for r in rows if r["role"] == "primary"],
            [r["name"] for r in rows if r["role"] == "featured"])


def _feature(cur, track: str, *names) -> None:
    """Featured rows on `track`, as a cut before today's reading wrote them:
    no source, where the derive wrote the same row too."""
    from uuid_utils import artist_uuid
    for name in names:
        aid = str(artist_uuid(name))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (aid, name))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'featured') "
                    "ON CONFLICT (track_id, role, artist_id) DO UPDATE SET source = NULL", (track, aid))


@pytest.mark.parametrize("tag, names, run, old, kept", (
    # 137936 and seven files more: "Levan" goes, "Stiven Rivic" stays
    ("Michael & Levan & Stiven Rivic", ("Michael", "Levan", "Stiven Rivic"), "Michael & Levan",
     ("Levan", "Stiven Rivic"), ["Stiven Rivic"]),
    # 139641: "Fila" goes, "Paul Thomas" stays
    ("Aly & Fila and Paul Thomas", ("Aly", "Fila", "Paul Thomas"), "Aly & Fila",
     ("Fila", "Paul Thomas"), ["Paul Thomas"]),
    # 139392: "Eli, Sean Doron" goes, "Jenia" stays, beside "Sean Doron"
    ("Jos & Eli, Sean Doron & Jenia", ("Jos", "Eli", "Sean Doron", "Jenia"), "Jos & Eli",
     ("Eli, Sean Doron", "Jenia"), ["Jenia", "Sean Doron"]),
))
def test_a_moved_file_s_track_loses_the_featured_credits_its_reading_contradicts(node, tag, names, run, old, kept):
    """A file read by its first word while MusicBrainz registered no run of
    its tag, with the credits an older cut wrote: once MusicBrainz registers
    the run, compound_case_v1 moves the file to the run's track, and that
    track loses the featured credits the tag spells inside the run or across
    its edge. Red before: the rename brought every old row along."""
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in names:
            s.artist(mbid(), name)
        _scan_song(f"Trance/{names[0]}", tag, "Song")
        assert _track_of(cur, "Song") == str(track_uuid("Song", names[0]))
        _feature(cur, _track_of(cur, "Song"), *old)
        s.artist(mbid(), run)
        st = _start(node)
        assert (st["names"], st["asked"], st["moved"]) == (1, 1, 1)
        assert _track_of(cur, "Song") == str(track_uuid("Song", run))
        assert _credits(cur, "Song") == ([run], kept)
        assert (_start(node)["moved"], _credits(cur, "Song")) == (0, ([run], kept))


def test_a_row_no_tag_spells_stays_and_a_feat_part_is_cut_at_its_separators(node):
    """A featured row the canon renamed to MusicBrainz's name ("Paul van
    Dyk", the tag's "PvD" an alias of it) is no span of the tag: nothing
    contradicts it, so it stays. A part of the feat. cut is cut at its own
    separators as the head is: "Lumen Drift feat. Moth Radio & Kite" keeps
    the "Moth Radio" and "Kite" rows an older cut wrote while MusicBrainz
    registers no "Moth Radio & Kite", and loses them once it does
    (CANON-WITH-4; CANON-WITH-3 dropped them on the absence of a reading
    that named them)."""
    import database
    from canon import occurrence
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Aly", "Fila", "Lumen Drift", "Moth Radio", "Kite"):
            s.artist(mbid(), name)
        s.artist(mbid(), "Paul van Dyk", aliases=("PvD",))
        _scan_song("Trance/Aly", "Aly & Fila and PvD", "Song")
        _feature(cur, _track_of(cur, "Song"), "Fila", "Paul van Dyk")
        _scan_song("Trance/Lumen Drift", "Lumen Drift feat. Moth Radio & Kite", "Signal Fires")
        signal = _track_of(cur, "Signal Fires")
        _feature(cur, signal, "Moth Radio & Kite", "Moth Radio", "Kite")
        s.artist(mbid(), "Aly & Fila")
        assert _start(node)["moved"] == 1
        assert _credits(cur, "Song") == (["Aly & Fila"], ["Paul van Dyk"])
        with database.SessionLocal() as db:
            assert occurrence.settle_featured(db, [signal]) == 0
            db.commit()
        assert _credits(cur, "Signal Fires") == (["Lumen Drift"], ["Kite", "Moth Radio", "Moth Radio & Kite"])
        s.artist(mbid(), "Moth Radio & Kite")
        with database.SessionLocal() as db:
            assert occurrence.settle_featured(db, [signal]) == 2
            db.commit()
        assert _credits(cur, "Signal Fires") == (["Lumen Drift"], ["Moth Radio & Kite"])


def test_a_tag_s_other_parts_are_featured_as_today_s_reading_cuts_it(node):
    """138606, "3 Access & You with Ovnimoon": read as three names, then as
    the duo MusicBrainz registers and Ovnimoon — the credits follow the cut
    with the file's move, as a fresh scan of the file writes them (B-539; no
    tag wrote one from 2026-12-02 to 2026-12-23)."""
    from uuid_utils import track_uuid
    tag = "3 Access & You with Ovnimoon"
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("3 Access", "You", "Ovnimoon"):
            s.artist(mbid(), name)
        _scan_song("Trance/3 Access", tag, "Song")
        assert _credits(cur, "Song") == (["3 Access"], ["Ovnimoon", "You"])
        s.artist(mbid(), "3 Access & You")
        assert _start(node)["moved"] == 1
        assert _track_of(cur, "Song") == str(track_uuid("Song", "3 Access & You"))
        fresh = ("Trance/3 Access & You", tag, "Other Song")
        _scan_song(*fresh)
        assert _credits(cur, "Song") == _credits(cur, "Other Song") == (["3 Access & You"], ["Ovnimoon"])


def test_a_copy_the_step_asks_and_does_not_move_loses_the_featured_credits_its_reading_contradicts(node):
    """125469, "Elton John, Years & Years": "Years & Years" is one part (a
    band MusicBrainz registers), so the file stays on Elton John's track and
    compound_case_v1 moves nothing — and the copy it asks loses, by the same
    writer, the featured credits the tag spells inside the band: "Years",
    never "Years & Years". Red before: "Years" stayed."""
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Elton John", "Years", "Years & Years"):
            s.artist(mbid(), name)
        _scan_song("Pop/Elton John", "Elton John, Years & Years", "It's a Sin")
        track = _track_of(cur, "It's a Sin")
        assert track == str(track_uuid("It's a Sin", "Elton John"))
        _feature(cur, track, "Years", "Years & Years")
        st = _start(node)
        assert (st["names"], st["asked"], st["moved"]) == (1, 1, 0)
        assert _track_of(cur, "It's a Sin") == track
        assert _credits(cur, "It's a Sin") == (["Elton John"], ["Years & Years"])


def test_a_track_two_files_share_keeps_what_no_tag_contradicts(node):
    """A track's credits are the track's: the file the step moves lands on
    the track another copy's file is on ("Michael & Levan feat. Paul
    Thomas"), and the track keeps Stiven Rivic and Paul Thomas, whom no tag
    contradicts, and drops the moved file's "Levan", which both tags spell
    inside the duo MusicBrainz registers. Red before: "Levan" stayed."""
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Michael", "Levan", "Stiven Rivic", "Paul Thomas"):
            s.artist(mbid(), name)
        _scan_song("Trance/Michael & Levan & Stiven Rivic", "Michael & Levan & Stiven Rivic", "Song")
        _feature(cur, _track_of(cur, "Song"), "Levan", "Stiven Rivic")
        _scan_song("Trance/Michael & Levan feat. Paul Thomas", "Michael & Levan feat. Paul Thomas", "Song")
        cur.execute("SELECT DISTINCT track_id::text AS t FROM media_files")
        tracks = sorted(r["t"] for r in cur.fetchall())
        shared = str(track_uuid("Song", "Michael & Levan"))
        assert tracks == sorted([str(track_uuid("Song", "Michael")), shared])
        _feature(cur, shared, "Paul Thomas")
        s.artist(mbid(), "Michael & Levan")
        st = _start(node)
        assert (st["asked"], st["moved"]) == (1, 1)
        cur.execute("SELECT DISTINCT track_id::text AS t FROM media_files")
        assert [r["t"] for r in cur.fetchall()] == [shared]
        assert _credits(cur, "Song") == (["Michael & Levan"], ["Paul Thomas", "Stiven Rivic"])


def test_a_featured_credit_musicbrainz_names_stays_whatever_the_tag_says(node, monkeypatch):
    """The rip 0.3.14 read whole ("Jeff Golub With Brian Auger"), with a row
    an older cut wrote on each of its tracks ("Brian"): compound_case_v1
    moves each file to the phantom's track, which keeps the featured credits
    it holds — Brian Auger on every one, Christopher Cross on the sixth,
    whom MusicBrainz's credit of its slot names though the tag does not —
    and "Brian", which no tag names as a span, so nothing contradicts it
    (CANON-WITH-4; CANON-WITH-3 dropped it, for no reading named it).

    MusicBrainz's credit of a slot keeps a row a tag contradicts: once
    MusicBrainz registers a band "Brian Auger & Christopher Cross" (made
    up) and the fifth and sixth files are re-tagged "Jeff Golub With Brian
    Auger & Christopher Cross", the tag names both members inside the band;
    the sixth keeps both (its slot's credit names them), the fifth keeps
    Brian Auger (its credit names him) and loses an older cut's Christopher
    Cross."""
    import database
    from canon import occurrence
    with _cur(node) as cur:
        _catalogue(Slice(cur.connection.cursor()))
        _artists(cur)
        album = _phantom()
        _as_0_3_14_read_it(cur, monkeypatch)
        for _n, t, _r in _rip(cur):
            _feature(cur, t, "Brian")
        assert _start(node)["moved"] == len(TRACKS)
        assert [(n, t) for n, t, _r in _rip(cur)] == _slots(cur, album)
        for n, (title, *_rest) in enumerate(TRACKS, 1):
            assert _credits(cur, title) == (
                ["Jeff Golub"], ["Brian", "Brian Auger", "Christopher Cross"] if n == WITH_CROSS
                else ["Brian", "Brian Auger"])
        fifth, sixth = (TRACKS[n - 1][0] for n in (WITH_CROSS - 1, WITH_CROSS))
        _feature(cur, _track_of(cur, fifth), "Christopher Cross")
        Slice(cur.connection.cursor()).artist(mbid(), "Brian Auger & Christopher Cross")
        cur.execute("UPDATE media_files SET raw_artist = %s WHERE track_number IN (%s, %s)",
                    (f"{TAG} & Christopher Cross", WITH_CROSS - 1, WITH_CROSS))
        with database.SessionLocal() as db:
            assert occurrence.settle_featured(db, [_track_of(cur, fifth), _track_of(cur, sixth)]) == 1
            db.commit()
        assert _credits(cur, fifth) == (["Jeff Golub"], ["Brian", "Brian Auger"])
        assert _credits(cur, sixth) == (["Jeff Golub"], ["Brian", "Brian Auger", "Christopher Cross"])


@pytest.mark.parametrize("old, kept", ((("Levan", "Stiven Rivic"), ["Stiven Rivic"]), (("Levan",), [])),
                         ids=("an older cut's", "the derive's"))
def test_a_file_re_read_under_a_tag_that_drops_a_part(node, old, kept):
    """The owner re-tags "Michael & Levan & Stiven Rivic" as "Michael &
    Levan": the re-read keeps the file's track (its artist read alike), and
    its settle takes off the older cut's "Levan", whom the tag names inside
    the duo MusicBrainz registers whole. Stiven Rivic, whom the tag no longer
    names, goes where the row is the one the tag wrote (B-539); a row of an
    older cut's nothing contradicts, so it stays."""
    import database
    import scanner
    from config import settings
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Michael", "Levan", "Stiven Rivic", "Michael & Levan"):
            s.artist(mbid(), name)
        _scan_song("Trance/Michael & Levan", "Michael & Levan & Stiven Rivic", "Song")
        track = str(track_uuid("Song", "Michael & Levan"))
        assert _track_of(cur, "Song") == track
        _feature(cur, track, *old)
        assert _credits(cur, "Song") == (["Michael & Levan"], ["Levan", "Stiven Rivic"])
        root = f"{settings.music_library_path}/Trance/Michael & Levan"
        md = {"file_path": f"{root}/01. Song.flac", "title": "Song", "artist": "Michael & Levan",
              "album_artist": None, "album": "Michael & Levan", "track_number": 1, "disc_number": 1,
              "duration_seconds": 240.0, "file_format": "FLAC", "is_lossless": True,
              "sample_rate": 44100, "bit_depth": 16}
        with database.SessionLocal() as db:
            row = db.execute(scanner._REREAD_ROWS_SQL, {"paths": [md["file_path"]]}).one()
        scanner.reread_metadata([(root, md, row)],
                                {md["file_path"]: ("Michael & Levan", "Michael & Levan & Stiven Rivic", None, None)},
                                {"errors": 0}, {}, set())
        assert _track_of(cur, "Song") == track
        assert _credits(cur, "Song") == (["Michael & Levan"], kept)


def test_a_track_whose_slot_this_node_holds_no_key_for_keeps_its_featured_credits(node):
    """A slot on the moved track whose release this node does not hold (a
    dump reloaded since the mint): MusicBrainz's word on its credit is not
    here, so the track keeps every featured row — the credit may name the
    "Levan" the tag contradicts, and a row goes only where it does not."""
    import uuid
    from uuid_utils import artist_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Michael", "Levan", "Stiven Rivic"):
            s.artist(mbid(), name)
        _scan_song("Trance/Michael", "Michael & Levan & Stiven Rivic", "Song")
        track = _track_of(cur, "Song")
        _feature(cur, track, "Levan", "Stiven Rivic")
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Elsewhere', %s)", (album, mbid()))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (album, str(artist_uuid("Michael"))))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid, length_ms) "
                    "VALUES (%s, %s, 1, 1, %s, 240000)", (album, track, mbid()))
        s.artist(mbid(), "Michael & Levan")
        assert _start(node)["moved"] == 1
        assert _credits(cur, "Song") == (["Michael & Levan"], ["Levan", "Stiven Rivic"])


# -- a featured row goes only where MusicBrainz contradicts its cut (CANON-WITH-4)
#
# The third release rehearsal on a copy of the master's data (2026-12-21):
# settle_featured removed 45 featured rows, 34 of them for the ABSENCE of a
# reading that named them — and today's reading is often undecided: it keeps
# "Peter Gabriel & Sinéad O'Connor" whole (until NAME-SPELL-1, 2026-12-23:
# name_parts folded no apostrophe, MusicBrainz writes "O’Connor"), a duo one
# of whose names MusicBrainz does not know, a head the feat. cut leaves
# whole. A step deletes an owner-visible row only on positive evidence that
# it is wrong: a featured
# row goes only where a tag of its track names it as a span that overlaps a
# part MusicBrainz registers whole without containing it — inside the part
# ("Levan" of "Michael & Levan"), or across its edge ("Eli, Sean Doron" of
# "Jos & Eli, Sean Doron & Jenia").

@pytest.mark.parametrize("tag, mb, rows, kept", (
    # 1 track each: MusicBrainz spells her "Sinéad O’Connor"
    ("Peter Gabriel & Sinéad O'Connor", ("Peter Gabriel", "Sinéad O\u2019Connor"),
     ("Sinéad O\u2019Connor",), ["Sinéad O\u2019Connor"]),
    ("Sinéad O'Connor & Terry Hall", ("Sinéad O\u2019Connor", "Terry Hall"), ("Terry Hall",), ["Terry Hall"]),
    # Eparrei: the head of the feat. cut is cut at its own separators;
    # "Like Mike" is a fragment of the duo MusicBrainz registers
    ("Dimitri Vegas & Like Mike, Diplo & Fatboy Slim feat. Bonde Do Role & Pin",
     ("Dimitri Vegas", "Like Mike", "Dimitri Vegas & Like Mike", "Diplo", "Fatboy Slim"),
     ("Like Mike", "Diplo", "Fatboy Slim", "Bonde Do Role & Pin"), ["Bonde Do Role & Pin", "Diplo", "Fatboy Slim"]),
    # 8 tracks: "Fenati At Piano" is no MusicBrainz artist; "The" stays as well
    ("Fenati At Piano With  Munich Machine, The", ("Munich Machine", "The"),
     ("Munich Machine", "The"), ["Munich Machine", "The"]),
    # duos MusicBrainz registers whole: a member's own credit goes
    ("Kobana & Yane3dots", ("Kobana & Yane3dots", "Kobana", "Yane3dots"), ("Yane3dots",), []),
    ("Napalm & D-Phrag", ("Napalm & D-Phrag", "Napalm", "D-Phrag"), ("D-Phrag",), []),
    # 6 tracks: the band, by its joining word in another spelling
    ("Johnny And The Hurricanes", ("Johnny and the Hurricanes", "The Hurricanes"), ("The Hurricanes",), []),
    # duos read whole only because one name is unknown to MusicBrainz
    ("John Noir & Archie Belov", ("Archie Belov",), ("Archie Belov",), ["Archie Belov"]),
    ("Amber Long & Robert Mason Deck", ("Amber Long",), ("Robert Mason Deck",), ["Robert Mason Deck"]),
    ("Vkira & Art In Motion", ("Art In Motion",), ("Art In Motion",), ["Art In Motion"]),
    ("Valentine Morgen & Rembrand", ("Rembrand",), ("Rembrand",), ["Rembrand"]),
    # "Let's Groove": a row no tag spells
    ("Earth, Wind & Fire", ("Earth, Wind & Fire", "Wisdome"), ("Wisdome",), ["Wisdome"]),
    # the rehearsal's right removals
    ("Michael & Levan & Stiven Rivic", ("Michael", "Levan", "Stiven Rivic", "Michael & Levan"),
     ("Levan", "Stiven Rivic"), ["Stiven Rivic"]),
    ("Aly & Fila and Paul Thomas", ("Aly", "Fila", "Paul Thomas", "Aly & Fila"),
     ("Fila", "Paul Thomas"), ["Paul Thomas"]),
    ("Jos & Eli, Sean Doron & Jenia", ("Jos", "Eli", "Sean Doron", "Jenia", "Jos & Eli"),
     ("Eli, Sean Doron", "Jenia"), ["Jenia"]),
    ("Elton John, Years & Years", ("Elton John", "Years", "Years & Years"),
     ("Years", "Years & Years"), ["Years & Years"]),
    # made up: two names MusicBrainz registers disagree on the cut — the
    # head's run is taken, and the other is no evidence against it
    ("Anna & Ben & Cleo", ("Anna", "Ben", "Cleo", "Anna & Ben", "Ben & Cleo"),
     ("Ben", "Ben & Cleo"), ["Ben & Cleo"]),
))
def test_a_featured_row_goes_only_where_musicbrainz_contradicts_its_cut(node, tag, mb, rows, kept):
    """The rehearsal's shapes, each a track with the featured rows an older
    cut wrote: a row stays unless the tag names it as a span that overlaps a
    part MusicBrainz registers whole without containing it ("Ben & Cleo",
    which MusicBrainz registers too, is no span it contradicts). Red before, for
    the rows kept here a reading left undecided: Sinéad O’Connor, Terry
    Hall, Diplo, Fatboy Slim, Munich Machine, The, the four duos' second
    names, Wisdome. The rows of no file's alone: the scan's own are off."""
    import database
    from canon import occurrence
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in mb:
            s.artist(mbid(), name)
        _scan_song("Shapes/Song", tag, "Song")
        track = _track_of(cur, "Song")
        cur.execute("DELETE FROM track_artists WHERE role = 'featured'")
        _feature(cur, track, *rows)
        with database.SessionLocal() as db:
            gone = occurrence.settle_featured(db, [track])
            db.commit()
        assert sorted(_credits(cur, "Song")[1]) == sorted(kept)
        assert gone == len(rows) - len(kept)
        with database.SessionLocal() as db:
            assert occurrence.settle_featured(db, [track]) == 0


def test_a_row_goes_where_every_tag_that_spells_it_contradicts_it(node):
    """A track's credits are the track's: a row one file's tag spells inside
    a part MusicBrainz registers whole stays where another file's tag on the
    track spells it as a part of its own ("Levan" of "Michael & Levan &
    Stiven Rivic" and of "Michael & Levan feat. Levan"), and goes once no
    tag does."""
    import database
    from canon import occurrence
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name in ("Michael", "Levan", "Stiven Rivic", "Michael & Levan"):
            s.artist(mbid(), name)
        _scan_song("Trance/Michael & Levan", "Michael & Levan & Stiven Rivic", "Song")
        _scan_song("Trance/Michael & Levan feat. Levan", "Michael & Levan feat. Levan", "Song")
        track = str(track_uuid("Song", "Michael & Levan"))
        cur.execute("SELECT DISTINCT track_id::text AS t FROM media_files")
        assert [r["t"] for r in cur.fetchall()] == [track]
        _feature(cur, track, "Levan")
        with database.SessionLocal() as db:
            assert occurrence.settle_featured(db, [track]) == 0
            db.commit()
        assert _credits(cur, "Song")[1] == ["Levan", "Stiven Rivic"]
        cur.execute("UPDATE media_files SET raw_artist = 'Michael & Levan' "
                    "WHERE raw_artist = 'Michael & Levan feat. Levan'")
        with database.SessionLocal() as db:
            assert occurrence.settle_featured(db, [track]) == 1
            db.commit()
        assert _credits(cur, "Song")[1] == ["Stiven Rivic"]


@pytest.mark.parametrize("answer", ("the duo", "another artist"))
def test_a_slice_node_contradicts_a_cut_only_as_musicbrainz_answers_it(node, monkeypatch, answer):
    """On a node fed by slices, a part the slice registers whole contradicts
    a featured row only as MusicBrainz's answer bears the part out
    (confirm.part_premise, as the reading's cut confirms one): the track
    keeps its rows while the answer is not here, and where MusicBrainz names
    the MBID otherwise."""
    import database
    import mb_answers
    from canon import occurrence
    from desktop.p2p import mb_asks
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        gids = {name: mbid() for name in ("Michael", "Levan", "Stiven Rivic", "Michael & Levan")}
        for name, gid in gids.items():
            s.artist(gid, name)
        _scan_song("Trance/Michael & Levan", "Michael & Levan & Stiven Rivic", "Song")
        _feature(cur, _track_of(cur, "Song"), "Levan", "Stiven Rivic")
        cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
        monkeypatch.setattr(mb_answers, "_wakers", {})
        mb = FakeMusicBrainz().install(monkeypatch)
        for name, gid in gids.items():
            mb.artist(gid, "Michael" if answer == "another artist" and name == "Michael & Levan" else name)

        def settle():
            with database.SessionLocal() as db:
                occurrence.settle_copies(db, complete=True, recredit=True)
                db.commit()

        settle()
        assert _credits(cur, "Song")[1] == ["Levan", "Stiven Rivic"]
        assert drain()
        for _ in range(6):
            settle()
            if not drain():
                break
        assert _credits(cur, "Song")[1] == (["Stiven Rivic"] if answer == "the duo" else ["Levan", "Stiven Rivic"])


# -- an alias that is the tag but for its marks (KEY-SCRIPT-2) ----------------

@pytest.mark.parametrize("others,reads", [
    ([], "Хвиля"),
    ([("Хвиля-2", ["ВИА Хвиля!"])], "ВИА Хвиля"),       # two artists' alias: no one's by itself
    ([("«ВИА» Хвиля", [])], "ВИА Хвиля"),               # another's own name
    ([("Гурт", ["ВИА & Хвиля"])], "Хвиля"),             # a credit's redirect onto a member
], ids=["one", "two", "name", "compound"])
def test_an_alias_but_for_its_marks_is_one_artists(node, others, reads):
    from canon.occurrence import _ArtistReading
    with node.cursor() as cur:
        s = Slice(cur)
        s.artist(mbid(), "Хвиля", aliases=["ВИА «Хвиля»"])
        for name, aliases in others:
            s.artist(mbid(), name, aliases=aliases)
    assert _ArtistReading()("ВИА Хвиля", "Best Songs", ["Берегова"], "Берегова", 200.0) == reads


def test_a_compounds_alias_but_for_its_marks_is_no_member(node):
    from canon.occurrence import _ArtistReading
    with node.cursor() as cur:
        Slice(cur).artist(mbid(), "Хвиля", aliases=["Хвиля & «Берег»"])
    assert _ArtistReading()("Хвиля & Берег", "Best Songs", ["Берегова"], "Берегова", 200.0) == "Хвиля & Берег"


# -- a name in the tag's spelling and in MusicBrainz's (NAME-SPELL-1, B-540) ---
#
# MusicBrainz writes "Sinéad O’Connor", "E‐Mantra" (U+2010), "Hernán
# Cattáneo"; a tag "Sinéad O'Connor", "E-Mantra", "Hernan Cattaneo". The
# reading's cut compared by lower() alone while the reading of a whole name
# folded accents and punctuation too: "Sinéad O'Connor" was her, "U2 & Sinéad
# O'Connor" one artist of that name (31 of the library's 3 377 tag artists).

SINEAD = "Sinéad O\u2019Connor"


@pytest.mark.parametrize("tag, mb, cut", (
    ("U2 & Sinéad O'Connor", ("U2", SINEAD), ["U2", "Sinéad O'Connor"]),
    ("U2 & Sine\u0301ad O`Connor", ("U2", SINEAD), ["U2", "Sine\u0301ad O`Connor"]),
    ("E-Mantra; Night Hex", ("E\u2010Mantra", "Night Hex"), ["E-Mantra", "Night Hex"]),
    ("Hernan Cattaneo & Soundexile", (("Hernán Cattáneo", ("Hernan Cattáneo",)), "Soundexile"),
     ["Hernan Cattaneo", "Soundexile"]),
    # a part known by an alias, its accent aside
    ("U2 & Shuhada' Sadaqat", ("U2", (SINEAD, ("Shuhada\u2019 Sadaqat",))), ["U2", "Shuhada' Sadaqat"]),
    # a whole, and a run of parts, MusicBrainz registers: her name for the duo
    ("Jonsi & Alex", ("Jónsi & Alex", ("Jónsi", ("Jonsi",)), "Alex"), ["Jonsi & Alex"]),
    ("Jonsi and Alex & Da", ("Jónsi & Alex", "Jonsi", "Alex", "Da"), ["Jonsi and Alex", "Da"]),
    # a whole MusicBrainz holds as an alias of an artist who is none of its
    # parts outweighs parts known but for an apostrophe or an accent...
    ("Lil' Jon & The East Side Boyz",
     (("Lil Jon & The East Side Boyz", ("Lil\u2019 Jon & The East Side Boyz",)),
      ("Lil Jon", ("Lil\u2019 Jon",)), "The East Side Boyz"), ["Lil' Jon & The East Side Boyz"]),
    ("Antonio Carlos & Jocafi", (("Antônio Carlos e Jocáfi", ("Antônio Carlos & Jocafi",)), "Antônio Carlos", "Jocáfi"),
     ["Antonio Carlos & Jocafi"]),
    # ...never parts known as they are spelt, nor where the alias is a
    # credit's, redirected onto a member
    ("Page & Plant", (("Jimmy Page & Robert Plant", ("Page & Plant",)), "Page", "Plant"), ["Page", "Plant"]),
    ("U2 & Sinead O'Connor", (("U2", ("U2 & Sinéad O\u2019Connor",)), SINEAD), ["U2", "Sinead O'Connor"]),
    # a person written last name first is no compound
    ("Dvorak, Antonin", ("Antonín Dvořák", "Dvorak", "Antonin"), ["Dvorak, Antonin"]),
    # a part no artist bears under any spelling
    ("U2 & Sinéad O'Conor", ("U2", SINEAD), ["U2 & Sinéad O'Conor"]),
))
def test_a_compounds_parts_are_known_but_for_accents_and_punctuation(node, tag, mb, cut):
    from canon.occurrence import _ArtistReading
    with node.cursor() as cur:
        s = Slice(cur)
        for name in mb:
            name, aliases = name if isinstance(name, tuple) else (name, ())
            s.artist(mbid(), name, aliases=aliases)
    assert _ArtistReading()._cut(tag) == cut


def test_a_part_one_artist_bears_as_spelt_is_that_artist_s_alone(node):
    """The spelling decides before the fold: "Ascent" is the artist of that
    name, never one of two with "Âscent" beside him — a part's MBID is
    written where one artist bears it (canon.content, the split's name
    path); a part no artist bears as spelt is every one that bears it but
    for accents, and a whole likewise."""
    from canon.content import name_parts
    from canon.match import match_whole_gids, part_mbids
    ascent, other, mantra, duo, accented = (mbid() for _ in range(5))
    with node.cursor() as cur:
        s = Slice(cur)
        for gid, name in ((ascent, "Ascent"), (other, "Âscent"), (mantra, "E\u2010Mantra"),
                          (duo, "Ascent & Da"), (accented, "Âscent & Da")):
            s.artist(gid, name)
    assert name_parts("Ascent, E-Mantra") == [("Ascent", [ascent]), ("E-Mantra", [mantra])]
    assert part_mbids("Àscent") == sorted((ascent, other))
    assert match_whole_gids("Ascent and Da") == [duo]
    assert sorted(match_whole_gids("Àscent & Da")) == sorted((duo, accented))


def test_a_slice_node_confirms_a_part_by_the_spellings_that_nominate_it(node):
    """The premise a node fed by slices holds a part, and a run of parts, to
    is the nomination's (canon.match.part_mbids, registered_whole), or a
    compound is cut on a dump node and whole on a slice node."""
    from canon import confirm
    her = {"name": SINEAD, "aliases": [{"name": "Shuhada\u2019 Sadaqat"}]}
    for part in ("Sinéad O'Connor", "sinead o`connor", "Sine\u0301ad O\u00b4Connor", "Shuhada' Sadaqat"):
        assert confirm.part_premise(part, her)
    assert not confirm.part_premise("Sinéad O'Conor", her)
    duo = {"name": "Jónsi & Alex", "aliases": [{"name": "Ríceboy & Sleeps"}]}
    assert confirm.part_premise("Jonsi and Alex", duo)
    assert not confirm.part_premise("Riceboy & Sleeps", duo)        # a run: never by an alias
    assert confirm.phantom_premise("Jonsi and Alex", duo)
    assert not confirm.phantom_premise("Riceboy & Sleeps", duo)


@pytest.mark.parametrize("fed", ("the dump", "slices"))
@pytest.mark.parametrize("tag, mb, head", (
    ("E-Mantra & Sinéad O`Connor", ("E\u2010Mantra", SINEAD), "E\u2010Mantra"),
    ("Jonsi & Alex", ("Jónsi & Alex", "Jonsi", "Alex"), "Jónsi & Alex")))
def test_a_respelt_compound_reads_one_way_with_the_dump_and_on_slices(node, monkeypatch, fed, tag, mb, head):
    import database
    import mb_answers
    from canon import occurrence
    from desktop.p2p import mb_asks
    from uuid_utils import track_uuid
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        gids = {name: mbid() for name in mb}
        for name, gid in gids.items():
            s.artist(gid, name)
        if fed == "slices":
            cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
            monkeypatch.setattr(mb_answers, "_wakers", {})
            fake = FakeMusicBrainz().install(monkeypatch)
            for name, gid in gids.items():
                fake.artist(gid, name)
        _scan_song("Respelt/Song", tag, "Song")
        for _ in range(6):
            with database.SessionLocal() as db:
                occurrence.settle_copies(db, complete=True)
                db.commit()
            if not drain():
                break
        assert _track_of(cur, "Song") == str(track_uuid("Song", head))


def test_the_split_s_credit_names_a_part_but_for_its_accent(node):
    """The recordings' credit that decides a split names every part
    MusicBrainz knows, accents and punctuation aside: the plan's most met
    credit, "U2 & Bono", is not "U2 & Sinead O'Connor", and the one that is
    gives the members in MusicBrainz's names and order. Red before: her part
    was unknown, and the most met credit split the row into U2 and Bono."""
    from canon import content
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        gids = {n: mbid() for n in ("U2", SINEAD, "Bono")}
        ids = {n: s.artist(g, n) for n, g in gids.items()}
        met = _credit(s, (ids["U2"], "U2", " & "), (ids["Bono"], "Bono", ""))
        hers = _credit(s, (ids[SINEAD], SINEAD, " & "), (ids["U2"], "U2", ""))
        recs = {}
        for i, cid in enumerate((met, met, hers)):
            recs[f"t{i}"] = mbid()
            s.cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, %s, %s, 1)",
                          (next(mb_fakes._ids), recs[f"t{i}"], f"Song {i}", cid))
        plan = {"albums": [{"recordings": recs}], "artist_mbids": [gids["U2"]]}
        assert content._collab_members(mbid(), "U2 & Sinead O'Connor", plan) == [
            (SINEAD, gids[SINEAD]), ("U2", gids["U2"])]


def _names_start(conn) -> dict:
    """name_spellings_v1 as a start runs it."""
    import db_migrate
    return db_migrate._replay_name_spellings(conn)


def test_the_name_spellings_step_moves_the_respelt_and_nothing_else(node, monkeypatch):
    """A library read by the cut of before: "Sinéad O'Connor & Terry Hall"
    and "U2 & Sinéad O'Connor" whole, "Jonsi & Alex" as "Jonsi". The step
    takes each file to the artist its tag names first, its listens, its
    analysis, its session's slot and its album's rating with it, and wakes
    both artists' canon; it asks no copy whose cut is as before (a plain
    compound, a feat., a whole kept by its alias), and the featured credit
    an older cut wrote stays. A second start moves nothing."""
    from canon import content, match
    from desktop.p2p import mb_slice_queries
    from uuid_utils import artist_uuid, track_uuid
    songs = {   # title: tag, the artist read before, after
        "All Kinds of Everything": ("Sinéad O'Connor & Terry Hall", "Sinéad O'Connor & Terry Hall", SINEAD),
        "I'm Not Your Baby": ("U2 & Sinéad O'Connor", "U2 & Sinéad O'Connor", "U2"),
        "Happiness": ("Jonsi & Alex", "Jonsi", "Jónsi & Alex"),
        "Get Low": ("Lil' Jon & The East Side Boyz",) + ("Lil' Jon & The East Side Boyz",) * 2,
        "Ghost Town": ("Terry Hall & U2", "Terry Hall", "Terry Hall"),
        "One": ("U2 feat. Sinéad O'Connor", "U2", "U2"),
        # cut as before, whole, but found by nobody then: an accent and a
        # joining word at once; the next one's joining word and hyphen were
        # found already
        "Moon River": ("Andre Kostelanetz & His Orchestra", "Andre Kostelanetz & His Orchestra",
                       "André Kostelanetz and His Orchestra"),
        "Misirlou": ("Dick Dale and His Del-Tones",) + ("Dick Dale & His Del\u2010Tones",) * 2,
    }
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name, *aliases in ((SINEAD,), ("Terry Hall",), ("U2",), ("Jónsi & Alex",), ("Jonsi",), ("Alex",),
                               ("Lil\u2019 Jon",), ("The East Side Boyz",),
                               ("André Kostelanetz and His Orchestra",), ("Dick Dale & His Del\u2010Tones",),
                               ("Lil Jon & The East Side Boyz", "Lil\u2019 Jon & The East Side Boyz")):
            s.artist(mbid(), name, aliases=aliases)
        with monkeypatch.context() as m:        # the cut's comparison until 0.3.19
            m.setattr(content, "part_mbids", lambda p: sorted(match._exact_mbids(p)))
            for mod in (match, content):
                m.setattr(mod, "registered_whole",
                          lambda names: match._by_spelling({n: match.joiner_spellings(n) for n in names}, "lower"))
            # the name after its cut: folded in its own spelling alone, so
            # this one's joining word and accent together named nobody
            real = mb_slice_queries.name_spellings
            m.setattr(mb_slice_queries, "name_spellings", lambda n: [n] if n.startswith("Andre ") else real(n))
            for title, (tag, _b, _a) in songs.items():
                _scan_song(f"{tag}/{title} EP", tag, title)
        before = {title: _track_of(cur, title) for title in songs}
        assert before == {t: str(track_uuid(t, b)) for t, (_tag, b, _a) in songs.items()}
        _feature(cur, before["All Kinds of Everything"], "Terry Hall")
        for i, t in enumerate(before.values()):
            for k in range(i + 1):
                cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) VALUES "
                            "(%s, '2026-12-01 20:00+00'::timestamptz + %s * interval '1 hour', true, 'sautium')",
                            (t, 10 * i + k))
        cur.execute("""INSERT INTO analysis_sources (track_id, media_file_id, chromaprint, duration_seconds)
                       SELECT track_id, id, 'AQAA' || id, duration_seconds FROM media_files""")
        cur.execute("""INSERT INTO audio_features (track_id, bpm, analysis_source_id)
                       SELECT track_id, 100 + media_file_id, id FROM analysis_sources""")
        cur.execute("""SELECT mf.raw_track_name AS title, av.album_id::text AS album, 100 + mf.id AS bpm
                         FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id""")
        rows = {r["title"]: r for r in cur.fetchall()}
        album = rows["All Kinds of Everything"]["album"]
        cur.execute("UPDATE albums SET user_rating = 4.5 WHERE id = %s", (album,))
        _session(cur, album, [before["All Kinds of Everything"]])
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        held = (_counts(cur), _card_counts(cur))

        st = _names_start(node)
        assert (st["names"], st["asked"], st["moved"]) == (4, 4, 4)
        after = {title: _track_of(cur, title) for title in songs}
        assert after == {t: str(track_uuid(t, a)) for t, (_tag, _b, a) in songs.items()}
        assert (_counts(cur), _card_counts(cur)) == held
        cur.execute("SELECT track_id::text AS t, count(*) AS n FROM listening_history GROUP BY 1")
        assert {r["t"]: r["n"] for r in cur.fetchall()} == {t: i for i, t in enumerate(after.values(), 1)}
        cur.execute("SELECT track_id::text AS t, bpm FROM audio_features")
        assert {r["t"]: r["bpm"] for r in cur.fetchall()} == {after[t]: r["bpm"] for t, r in rows.items()}
        cur.execute("SELECT st.track_id::text AS t, a.user_rating AS r FROM session_tracks st "
                    "JOIN albums a ON a.id = st.album_id")
        assert [(r["t"], float(r["r"])) for r in cur.fetchall()] == [(after["All Kinds of Everything"], 4.5)]
        assert _credits(cur, "All Kinds of Everything") == ([SINEAD], ["Terry Hall"])
        cur.execute("SELECT id::text AS id FROM artists WHERE last_mb_sync IS NULL")
        woken = {r["id"] for r in cur.fetchall()}
        assert {str(artist_uuid(n)) for n in (SINEAD, "U2", "Jónsi & Alex")} <= woken
        assert str(artist_uuid("Terry Hall")) not in woken
        for title in ("All Kinds of Everything", "I'm Not Your Baby"):
            _nothing_on_the_compound(cur, songs[title][0])
        assert _names_start(node)["moved"] == 0
        assert {title: _track_of(cur, title) for title in songs} == after


@pytest.mark.parametrize("fed", ("the dump", "slices"))
def test_a_split_names_a_member_as_musicbrainz_does(node, monkeypatch, fed):
    """The head of a feat. cut stays a row of its own ("Hernan Cattaneo &
    Soundexile feat. Da") and the canon's split writes its members: the one
    artist a part names, under MusicBrainz's name for him, so his MBID stays
    on the row that bears it. Red without it, once a part is known but for
    its accent (before, by an alias): a row "Hernan Cattaneo" was made and
    took the MBID of "Hernán Cattáneo"."""
    import mb_answers
    from desktop.p2p import mb_asks
    from desktop.p2p.mb_slice_queries import name_key
    from uuid_utils import artist_uuid
    gids = {name: mbid() for name in ("Hernán Cattáneo", "Soundexile", "Da")}
    head = "Hernan Cattaneo & Soundexile"
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        for name, gid in gids.items():
            s.artist(gid, name)
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Hernán Cattáneo')",
                    (str(artist_uuid("Hernán Cattáneo")),))
        _bind(cur, "Hernán Cattáneo", gids["Hernán Cattáneo"])
        if fed == "slices":
            cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
            cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (%s, 0)", (name_key(head),))
            monkeypatch.setattr(mb_answers, "_wakers", {})
            fake = FakeMusicBrainz().install(monkeypatch)
            for name, gid in gids.items():
                fake.artist(gid, name)
        _scan_song("Cattaneo/Song", f"{head} feat. Da", "Song")
        for _ in range(6):
            _canon(take_arriving=True)
            if not drain():
                break
        cur.execute("""SELECT a.name, m.role::text AS role FROM artist_members m
                         JOIN artists a ON a.id = m.member_artist_id
                        WHERE m.compound_artist_id = %s ORDER BY 2 DESC""", (str(artist_uuid(head)),))
        assert [(r["name"], r["role"]) for r in cur.fetchall()] == [
            ("Hernán Cattáneo", "primary"), ("Soundexile", "featured")]
        assert _bound(cur) == [(n, gids[n]) for n in ("Hernán Cattáneo", "Soundexile")]
        cur.execute("SELECT count(*) AS n FROM artists WHERE name = 'Hernan Cattaneo'")
        assert cur.fetchone()["n"] == 0
