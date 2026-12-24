"""A name MusicBrainz registers whole is one artist, whatever word stands
inside it (CANON-MEND-2, 2026-12-24): "Boy Meets Girl" and "MC 900 Ft. Jesus"
were read as "Boy" and "MC 900", with "Girl" and "Jesus" for guests, because
"ft.", "vs.", "pres.", "aka" and "meets" always cut a credit (canon.split).
They cut now where MusicBrainz registers no name around the word; "feat." and
"featuring" cut as before.

The file's artist is part of its track's id, so it must end the same on a
node that holds MusicBrainz's dump and on one fed by slices, in whatever
order the slices and MusicBrainz's answers come: such a node asks the other
nodes for the names the word may stand inside, has the file on the credit's
first name until one is brought, and reads it again then. The slices come in
here by the real client, asked for by the real pool.

On a real PostgreSQL built from the migrations; skipped without a cluster."""

import itertools
import random
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from desktop.p2p.mb_slice_queries import joiner_spellings, name_key, names_around, names_read  # noqa: E402
from mb_fakes import FakeMusicBrainz, Slice, credit, drain, mbid  # noqa: E402
from tests.slice_certs import Peer, Subtree, dump_version, mb_entry, pub, trust  # noqa: E402
from tests.test_canon_with_db import _canon, _cur, node  # noqa: E402,F401
from tests.test_copy_removal_db import library  # noqa: E402,F401


# -- the cut, with MusicBrainz's word given ------------------------------------

@pytest.mark.parametrize("tag, registered, parts", (
    ("Boy Meets Girl", {"Boy Meets Girl"}, None),
    ("Boy Meets Girl", set(), ["Boy", "Girl"]),
    ("MC 900 Ft. Jesus", {"MC 900 Ft. Jesus"}, None),
    ("Boy Meets Girl & Ann", {"Boy Meets Girl"}, None),            # the "&" is name_parts'
    ("Ann & Boy Meets Girl", {"Boy Meets Girl"}, None),
    ("Boy Meets Girl feat. Ann", {"Boy Meets Girl"}, ["Boy Meets Girl", "Ann"]),
    ("Boy Meets Girl vs. Ann", {"Boy Meets Girl"}, ["Boy Meets Girl", "Ann"]),
    ("Boy Meets Girl vs. Art vs. Science", {"Boy Meets Girl", "Art vs. Science"},
     ["Boy Meets Girl", "Art vs. Science"]),
    ("Ann vs. Bob vs. Carl", {"Bob vs. Carl"}, ["Ann", "Bob vs. Carl"]),
    ("Ann vs. Bob", {"Ann", "Bob"}, ["Ann", "Bob"]),
    ("Ann pres. Bob", set(), ["Ann", "Bob"]),
    ("Ann aka Bob", set(), ["Ann", "Bob"]),
    # "feat." cuts whatever is registered
    ("Ann feat. Bob", {"Ann feat. Bob"}, ["Ann", "Bob"]),
    ("Ann Featuring Bob", {"Ann Featuring Bob"}, ["Ann", "Bob"]),
    # a run never reaches across a list's own separator
    ("Ann, Boy Meets Girl", {"Boy Meets Girl"}, None),
    ("Ann; Bob vs. Carl", {"Ann; Bob"}, ["Ann; Bob", "Carl"]),
    # no word, no question
    ("Simon & Garfunkel", set(), None),
))
def test_a_joining_word_cuts_but_inside_a_registered_name(tag, registered, parts):
    from canon.split import detect_compound_type
    found = detect_compound_type(tag, lambda names: registered & set(names))
    assert (found and found[2]) == parts


def test_a_name_with_no_joining_word_asks_musicbrainz_nothing():
    from canon.split import detect_compound_type
    asked = []
    for tag in ("Ann", "Ann & Bob", "Ann feat. Bob", "Aftermeets", "Meets Ann", "Ann Meets"):
        detect_compound_type(tag, lambda names: asked.append(names) or ())
    assert asked == []


def test_the_names_a_joining_word_may_stand_inside():
    """What the canon looks up and what the pool asks are one list: the whole
    name, and the runs around the word up to "feat." and a list's separator."""
    def names(tag):
        return sorted({n for _at, ns in names_around(tag) for n in ns})
    assert names("Boy Meets Girl") == ["Boy Meets Girl"]
    assert names("Boy  Meets Girl feat. Ann") == ["Boy Meets Girl"]
    assert names("Boy Meets Girl & Ann") == ["Boy Meets Girl", "Boy Meets Girl & Ann"]
    assert names("Ann, Boy Meets Girl") == ["Ann, Boy Meets Girl", "Boy Meets Girl"]
    assert names("Ann feat. Bob") == names("Ann & Bob") == names("Aftermeets") == []


def test_a_tag_of_a_thousand_joining_words_is_cut_at_once():
    """A tag is anybody's text: the names looked up are bounded by what a
    name may be long, not by the square of the tag's words."""
    from canon.split import detect_compound_type
    asked = []
    found = detect_compound_type(" vs ".join(f"A{n}" for n in range(1000)), lambda names: asked.extend(names) or ())
    assert len(found[2]) == 1000 and len(asked) < 10_000 and max(map(len, asked)) <= 255
    # a DJ mix's dozen asks the other nodes for its short runs and itself
    mix = " vs ".join(f"DJ {n}" for n in "ABCDEFGHIJKL")
    assert names_read(mix) == {mix} | {" vs ".join(f"DJ {n}" for n in "ABCDEFGHIJKL"[i:i + k])
                                       for k in (2, 3, 4) for i in range(13 - k)}


def test_the_pool_asks_for_the_names_the_canon_looks_up():
    """Off the tag as the canon cleans it, with the parts of a list beside the
    word: "Ann" tells whether "Boy Meets Girl & Ann" are two."""
    assert names_read("Boy Meets Girl") == names_read("VA/Boy Meets Girl") == {"Boy Meets Girl"}
    assert names_read("Boy\u00a0Meets  Girl pres.") == {"Boy Meets Girl", "Boy\u00a0Meets Girl"}
    assert names_read("Boy Meets Girl & Ann, Bob") == {"Boy Meets Girl & Ann, Bob", "Boy Meets Girl & Ann",
                                                       "Boy Meets Girl", "Ann", "Bob", "Ann, Bob"}
    assert "Simon & Garfunkel" in names_read("Simon & Garfunkel & Boy Meets Girl")
    assert names_read("Boy Meets Girl & Ann feat. Bob") == {"Boy Meets Girl", "Boy Meets Girl & Ann"}


def test_an_abbreviation_s_full_stop_is_a_spelling():
    """MusicBrainz writes "MC 900 Ft Jesus" and "10 Ft. Ganja Plant": the
    slice server and the canon probe both."""
    assert set(joiner_spellings("MC 900 Ft. Jesus")) == {"MC 900 Ft. Jesus", "MC 900 Ft Jesus"}
    assert set(joiner_spellings("Art vs Science")) == {"Art vs Science", "Art vs. Science"}
    assert joiner_spellings("Boy Meets Girl") == ["Boy Meets Girl"]


# -- the files, on a node with the dump and on one fed by slices ---------------

# MusicBrainz, in small: each piece an artist of its own as well
WORLD = {n: mbid() for n in ("Boy Meets Girl", "Boy", "Girl", "MC 900 Ft Jesus", "Jesus", "Ann", "Bob", "Cyd",
                             "Björk", "Bjork vs. Foo")}
# title: the tag, its artist and its guests
SONGS = {
    "Bring Down the Moon": ("Boy Meets Girl", "Boy Meets Girl", []),
    "Falling Elevators": ("MC 900 Ft. Jesus", "MC 900 Ft Jesus", []),
    "Stormy Love": ("Boy Meets Girl & Ann", "Boy Meets Girl", ["Ann"]),
    "Stay Forever": ("Ann vs. Bob", "Ann", ["Bob"]),
    # an album of the first name's own, which keeps his row owned
    "Solo Flight": ("Boy", "Boy", []),
    # a name beside it that no other file asks for
    "Night Swim": ("Boy Meets Girl & Cyd", "Boy Meets Girl", ["Cyd"]),
    # a tag the canon cleans before it cuts
    "Sampler Cut": ("Boy Meets Girl/VARIOUS", "Boy Meets Girl", []),
    # the first name is another spelling's artist
    "Cold Harbour": ("Bjork vs. Foo", "Bjork vs. Foo", []),
}


def _scan(only=SONGS) -> None:
    import scanner
    from config import settings
    for title in only:
        tag = SONGS[title][0]
        root = f"{settings.music_library_path}/Pop/{tag}/{title} EP"
        scanner.import_metadata([(root, {
            "file_path": f"{root}/01. {title}.flac", "title": title, "artist": tag, "album_artist": tag,
            "album": f"{title} EP", "track_number": 1, "disc_number": 1, "duration_seconds": 240.0,
            "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16})],
            sink=scanner.LOCAL_FILES, stats={})


def _state(cur) -> dict:
    """title: its track's id, its artists, its guests, its album's artists —
    each by the row's key (normalize), a row's name being its first writer's
    until the canon binds it."""
    from uuid_utils import normalize
    cur.execute("""
        SELECT mf.raw_track_name AS title, mf.track_id::text AS track,
               ARRAY(SELECT a.name FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
                      WHERE ta.track_id = mf.track_id AND ta.role = 'primary' ORDER BY 1) AS artists,
               ARRAY(SELECT a.name FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
                      WHERE ta.track_id = mf.track_id AND ta.role = 'featured' ORDER BY 1) AS guests,
               ARRAY(SELECT a.name FROM album_artists aa JOIN artists a ON a.id = aa.artist_id
                      WHERE aa.album_id = av.album_id ORDER BY 1) AS album
          FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id""")
    return {r["title"]: (r["track"], *([normalize(n) for n in r[k]] for k in ("artists", "guests", "album")))
            for r in cur.fetchall()}


def _expected() -> dict:
    from uuid_utils import normalize, track_uuid
    return {title: (str(track_uuid(title, artist)), [normalize(artist)], [normalize(g) for g in guests],
                    [normalize(artist)])
            for title, (_tag, artist, guests) in SONGS.items()}


def _cut_expected(bjork="Bjork") -> dict:
    """As every node read them before, and one that holds no slice yet does."""
    from uuid_utils import normalize, track_uuid
    firsts = {"Bring Down the Moon": "Boy", "Falling Elevators": "MC 900", "Stormy Love": "Boy",
              "Stay Forever": "Ann", "Solo Flight": "Boy", "Night Swim": "Boy", "Sampler Cut": "Boy",
              "Cold Harbour": bjork}
    return {title: (str(track_uuid(title, artist)), normalize(artist)) for title, artist in firsts.items()}


class Slices:
    """The other nodes: each answers a name asked of it with MusicBrainz's
    artist of that name, or with none, signed; and MusicBrainz itself, for
    the answers that bear a slice out."""

    def __init__(self, conn, dsn, monkeypatch):
        import mb_answers
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from desktop.p2p import mb_asks
        self.conn, self.dsn, self.key = conn, dsn, Ed25519PrivateKey.generate()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
            cur.execute("TRUNCATE mb_slice_fetches, mb_slice_blobs, slice_index, slice_check_plans CASCADE")
        trust(monkeypatch)
        # whose answers have all come, as main._register_mb_wakers hands them
        # to the canon
        self.ready: list = []
        monkeypatch.setattr(mb_answers, "_wakers", {"owned_artist": self.ready.extend})
        self.mb = FakeMusicBrainz().install(monkeypatch)
        for name, gid in WORLD.items():
            self.mb.artist(gid, name)
        self.ids = {name: n for n, name in enumerate(WORLD, 9_000_000)}

    def pending(self) -> list:
        from desktop.p2p.mb_slice_queries import pending_slice_names
        return pending_slice_names(self.conn, limit=100)

    def _entry(self, asked: str) -> dict:
        # as a dump node matches it: by every spelling of the joining word
        spelt = {name_key(v) for v in joiner_spellings(asked)}
        name = next((n for n in WORLD if name_key(n) in spelt), None)
        if name is None:
            return mb_entry(self.key, asked, {"dump_version": dump_version(3), "artists_matched": {asked: []},
                                              "truncated": [], "tables": {}})
        held = Subtree(name, gid=WORLD[name], artist_id=self.ids[name])
        return mb_entry(self.key, asked, {**held.one(), "artists_matched": {asked: [self.ids[name]]}})

    def bring(self, names) -> None:
        from desktop.mb_slice_client import MBSliceClient
        client = MBSliceClient(Peer({n: self._entry(n) for n in names}, pub(self.key)), db_dsn=self.dsn)
        try:
            stats = client.run(list(names))
        finally:
            client.close()
        assert not stats.get("error") and not stats["missing"], stats


    def answered(self) -> bool:
        """MusicBrainz's queued answers come, and the canon of the artists
        that waited on them runs; False where none was queued."""
        from canon import content
        came = drain()
        if self.ready:
            content.canonicalize_pending(artist_ids=sorted(set(self.ready)), take_arriving=False)
            self.ready.clear()
        return bool(came)


def _settled(cur, slices=None) -> dict:
    """The import's canon until nothing waits; the state it ends in, which one
    more pass keeps."""
    _canon(take_arriving=False)
    while slices is not None and slices.answered():
        pass
    state = _state(cur)
    cur.execute("UPDATE artists SET last_mb_sync = NULL")
    _canon(take_arriving=False)
    assert _state(cur) == state
    return state


def _dump_rows(cur) -> None:
    s = Slice(cur.connection.cursor())
    for name, gid in WORLD.items():
        s.artist(gid, name)


def test_a_node_with_the_dump_reads_the_registered_name_whole(node):  # noqa: F811
    with _cur(node) as cur:
        _dump_rows(cur)
        _scan()
        assert _state(cur) == _expected()           # at the scan, no pass needed
        assert _settled(cur) == _expected()


def test_a_node_fed_by_slices_ends_as_the_dump_has_it(node, scratch_dsn, monkeypatch):  # noqa: F811
    """The files are scanned first and stand on the credit's first name; the
    pool asks for the names around the word; their slices come and the files
    go to the ids a node with the dump gave them, the album's credit after
    them, "Girl" no guest of anybody's."""
    slices = Slices(node, scratch_dsn, monkeypatch)
    with _cur(node) as cur:
        _scan()
        _settled(cur, slices)
        assert {t: (track, artists[0]) for t, (track, artists, _g, _a) in _state(cur).items()} == _cut_expected()
        pending = slices.pending()
        assert {"boy meets girl", "mc 900 ft. jesus", "boy meets girl & ann", "ann vs. bob"} <= set(pending)
        while pending:
            slices.bring(pending)
            _settled(cur, slices)
            pending = slices.pending()
        assert _state(cur) == _expected()


@pytest.mark.parametrize("seed", range(6))
def test_whatever_the_order_the_slices_and_the_answers_come_in(node, scratch_dsn, monkeypatch, seed):  # noqa: F811
    """Name by name in a random order, a scan of some files between, the
    canon run or not and MusicBrainz's answers in or not between two of them:
    one end state, the dump's."""
    rnd = random.Random(seed)
    slices = Slices(node, scratch_dsn, monkeypatch)
    titles = rnd.sample(sorted(SONGS), len(SONGS))
    with _cur(node) as cur:
        for step in itertools.count():
            if titles and (step == 0 or rnd.random() < 0.4):
                _scan([titles.pop()])
            pending = slices.pending()
            if not pending and not titles:
                break
            if pending:
                slices.bring(rnd.sample(sorted(pending), min(len(pending), rnd.randint(1, 3))))
            if rnd.random() < 0.5:
                _canon(take_arriving=False)
            if rnd.random() < 0.5:
                slices.answered()
        assert _settled(cur, slices) == _expected()


def test_a_name_musicbrainz_does_not_register_is_cut_on_both_kinds_of_node(node, scratch_dsn, monkeypatch):  # noqa: F811
    """"Ann vs. Bob", two artists: cut at once, and a signed zero-match for
    the whole name moves nothing and is not asked again."""
    slices = Slices(node, scratch_dsn, monkeypatch)
    with _cur(node) as cur:
        _scan(["Stay Forever"])
        while slices.pending():
            slices.bring(slices.pending())
        assert _settled(cur, slices) == {"Stay Forever": _expected()["Stay Forever"]}
        assert "ann vs. bob" not in slices.pending()


def test_a_slice_musicbrainz_does_not_bear_out_leaves_the_cut(node, scratch_dsn, monkeypatch):  # noqa: F811
    """The slice's author says "Ann vs. Bob" is one artist; MusicBrainz, asked
    by its MBID, says that MBID is somebody else: the files stay where a node
    with the dump has them."""
    slices = Slices(node, scratch_dsn, monkeypatch)
    forged = mbid()
    slices.mb.artist(forged, "Somebody Else")
    with _cur(node) as cur:
        _scan(["Stay Forever"])
        s = Slice(cur.connection.cursor())
        s.artist(forged, "Ann vs. Bob")
        cur.execute("UPDATE artists SET last_mb_sync = NULL")
        while slices.pending():
            slices.bring(slices.pending())
        assert _settled(cur, slices) == {"Stay Forever": _expected()["Stay Forever"]}


# -- a node that cut them before -----------------------------------------------

def _whole_names_start(conn) -> dict:
    """whole_names_v1 as a start runs it."""
    import db_migrate
    return db_migrate._replay_whole_names(conn)


def test_the_files_cut_before_go_to_the_whole_name_at_a_start(node, monkeypatch):  # noqa: F811
    """A library read while a joining word always cut. The step settles the
    copies whose tag is read otherwise now, listens with them, and asks no
    other; a second start moves nothing."""
    from canon.occurrence import _ArtistReading
    with _cur(node) as cur:
        _dump_rows(cur)
        with monkeypatch.context() as m:
            m.setattr(_ArtistReading, "_registered", lambda self, names: set())
            _scan()
            _settled(cur)
        before = _state(cur)
        assert {t: (track, artists[0]) for t, (track, artists, _g, _a) in before.items()} == _cut_expected("Björk")
        assert [before[t][3] for t in ("Bring Down the Moon", "Stormy Love")] == [["boy"], ["boy"]]
        for track, *_ in before.values():
            cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                        "VALUES (%s, '2026-12-01 20:00+00', true, 'sautium')", (track,))
        st = _whole_names_start(node)
        assert (st["names"], st["asked"], st["moved"]) == (6, 6, 6)
        assert _state(cur) == _expected()
        cur.execute("SELECT count(*) AS n FROM listening_history h JOIN media_files mf USING (track_id)")
        assert cur.fetchone()["n"] == len(SONGS)
        assert _whole_names_start(node)["moved"] == 0
        assert _settled(cur) == _expected()


def test_an_album_whose_files_name_guests_too_follows_its_own_credit_tag(node, scratch_dsn, monkeypatch):  # noqa: F811
    """One file tagged "Boy Meets Girl", one "Boy Meets Girl feat. Ann", the
    album artist "Boy Meets Girl": the album's credit goes with its files."""
    import scanner
    from config import settings
    slices = Slices(node, scratch_dsn, monkeypatch)
    root = f"{settings.music_library_path}/Pop/Boy Meets Girl/Reel"
    with _cur(node) as cur:
        for n, artist in enumerate(("Boy Meets Girl", "Boy Meets Girl feat. Ann"), 1):
            scanner.import_metadata([(root, {
                "file_path": f"{root}/0{n}. Song {n}.flac", "title": f"Song {n}", "artist": artist,
                "album_artist": "Boy Meets Girl", "album": "Reel", "track_number": n, "disc_number": 1,
                "duration_seconds": 240.0, "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100,
                "bit_depth": 16})], sink=scanner.LOCAL_FILES, stats={})
            _settled(cur, slices)
        # "feat." cuts first, so the second stands on the whole name already
        assert {t: (a, al) for t, (_t, a, _g, al) in _state(cur).items()} == {
            "Song 1": (["boy"], ["boy"]), "Song 2": (["boy meets girl"], ["boy"])}
        while slices.pending():
            slices.bring(slices.pending())
            state = _settled(cur, slices)
        assert {(a[0], al[0]) for _t, a, _g, al in state.values()} == {("boy meets girl", "boy meets girl")}


@pytest.mark.parametrize("by, taken", [("a looser candidate", "Stone Gardens"),
                                       ("the AI canon's word", "Weather Choir")])
def test_an_album_whose_first_name_was_taken_for_another_follows_too(node, monkeypatch, by, taken):  # noqa: F811
    """"The Stone Gardens vs. Foo" cut, its first name read as another's: the
    album's credit goes to the whole name with its files, and that artist's
    MBID stays with him."""
    import scanner
    from canon.occurrence import _ArtistReading
    from config import settings
    root = f"{settings.music_library_path}/Pop/Weathervane"
    gid = mbid()
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        c = s.credit((s.artist(gid, taken), taken))
        s.artist(mbid(), "The Stone Gardens vs. Foo")
        if by == "a looser candidate":
            s.release(mbid(), "Weathervane", s.release_group(mbid(), "Weathervane", c), c,
                      [("Harbour", 240_000, mbid())])
        else:
            cur.execute("INSERT INTO ai_artist_verdicts (name, mb_name, mbid) VALUES "
                        "('The Stone Gardens', %s, %s)", (taken, gid))
        with monkeypatch.context() as m:
            m.setattr(_ArtistReading, "_registered", lambda self, names: set())
            scanner.import_metadata([(root, {
                "file_path": f"{root}/01. Harbour.flac", "title": "Harbour", "artist": "The Stone Gardens vs. Foo",
                "album_artist": "The Stone Gardens vs. Foo", "album": "Weathervane", "track_number": 1,
                "disc_number": 1, "duration_seconds": 240.0, "file_format": "FLAC", "is_lossless": True,
                "sample_rate": 44100, "bit_depth": 16})], sink=scanner.LOCAL_FILES, stats={})
        (_track, artists, _guests, album) = _state(cur)["Harbour"]
        assert artists == album == [taken.lower()]
        cur.execute("UPDATE album_artists SET mbid = %s", (gid,))
        assert _whole_names_start(node)["moved"] == 1
        (_track, artists, _guests, album) = _state(cur)["Harbour"]
        assert (artists, album) == (["the stone gardens vs foo"], ["the stone gardens vs foo"])
        cur.execute("SELECT mbid FROM album_artists")
        assert [r["mbid"] for r in cur.fetchall()] == [None]


def test_an_album_of_the_first_name_s_own_keeps_its_credit(node):  # noqa: F811
    """An album whose own artist tag is "Boy", its songs tagged "Boy Meets
    Girl": the credit is the tag's, not the cut's, and stays."""
    import scanner
    from config import settings
    with _cur(node) as cur:
        _dump_rows(cur)
        root = f"{settings.music_library_path}/Pop/Boy/Solo"
        scanner.import_metadata([(root, {
            "file_path": f"{root}/01. Song.flac", "title": "Song", "artist": "Boy Meets Girl",
            "album_artist": "Boy", "album": "Solo", "track_number": 1, "disc_number": 1,
            "duration_seconds": 240.0, "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100,
            "bit_depth": 16})], sink=scanner.LOCAL_FILES, stats={})
        (_track, artists, _guests, album) = _settled(cur)["Song"]
        assert (artists, album) == (["boy meets girl"], ["boy"])


# -- the slice that wakes a file, and the readers beside the files -------------

def _file(title, artist, album):
    import scanner
    from config import settings
    root = f"{settings.music_library_path}/Pop/{album} {title}"
    scanner.import_metadata([(root, {
        "file_path": f"{root}/01. {title}.flac", "title": title, "artist": artist, "album_artist": artist,
        "album": album, "track_number": 1, "disc_number": 1, "duration_seconds": 240.0, "file_format": "FLAC",
        "is_lossless": True, "sample_rate": 44100, "bit_depth": 16})], sink=scanner.LOCAL_FILES, stats={})


@pytest.mark.parametrize("tag, first, whole", [("Boy  Meets   Girl", "boy", "boy meets girl"),
                                               ("MC 900 Ft. Jesus", "mc 900 ft jesus", "mc 900 ft jesus")])
def test_a_file_is_read_again_when_the_slice_of_its_whole_name_comes(node, scratch_dsn, monkeypatch,  # noqa: F811
                                                                     tag, first, whole):
    """`first`: the slice that comes before the tag's own."""
    slices = Slices(node, scratch_dsn, monkeypatch)
    with _cur(node) as cur:
        _file("Song", tag, "Reel")
        slices.bring([first])
        _settled(cur, slices)
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        slices.bring([" ".join(tag.lower().split())])
        _canon(take_arriving=False)
        while slices.answered():
            pass
        assert _state(cur)["Song"][1] == [whole]


@pytest.mark.parametrize("late", [False, True])
def test_a_similar_name_is_left_once_his_own_slice_holds_no_such_song(node, scratch_dsn, monkeypatch,  # noqa: F811
                                                                      late):
    """A file of "Stone Garden" stands on "Stone Gardens" by the album's title
    alone until the slice of Stone Gardens says what he recorded."""
    gardens, name = mbid(), "Stone Gardens"
    monkeypatch.setitem(WORLD, name, gardens)
    slices = Slices(node, scratch_dsn, monkeypatch)
    slices.mb.release_group(mbid(), "Live", credit((name, gardens)))
    with _cur(node) as cur:
        cur.execute("INSERT INTO mb_artist (id, gid, name, sort_name) VALUES (%s, %s, %s, %s)",
                    (slices.ids[name], gardens, name, name))      # another's guest
        if not late:
            slices.bring(["stone gardens"])
        _file("Wheat", "Stone Garden", "Live")
        _settled(cur, slices)
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        assert _state(cur)["Wheat"][1] == (["stone gardens"] if late else ["stone garden"])
        if late:
            assert "stone gardens" in slices.pending()
            slices.bring(["stone gardens"])
        _canon(take_arriving=False)
        while slices.answered():
            pass
        assert _state(cur)["Wheat"][1] == ["stone garden"]


def test_a_scrobble_s_credit_is_read_as_a_file_s_is(node, scratch_dsn, monkeypatch):  # noqa: F811
    """On a node fed by slices MusicBrainz's answer bears the slice's row out
    before the name is whole; while a dump is loaded the word cuts."""
    from canon.scrobbles import _Credits
    with _cur(node) as cur:
        slices = Slices(node, scratch_dsn, monkeypatch)
        assert _Credits().names("Boy Meets Girl") == (["Boy Meets Girl", "Boy"], set())
        slices.bring(["boy meets girl"])
        names, lacking = _Credits().names("Boy Meets Girl")
        assert names == ["Boy Meets Girl"] and lacking == {("artist", WORLD["Boy Meets Girl"])}
        import mb_answers
        mb_answers.enqueue(sorted(lacking), mb_answers.PRIORITY_LISTENING, "scrobble_name", "boy")
        drain()
        assert _Credits().names("Boy Meets Girl") == (["Boy Meets Girl"], set())
        assert _Credits(loading=True).names("Boy Meets Girl")[0] == ["Boy Meets Girl", "Boy"]
        assert _Credits().names("Boy Meets Girl feat. Ann")[0][-1] == "Boy Meets Girl"
        assert _Credits().names("Ann vs. Bob")[0][-1] == "Ann"


def test_a_play_and_an_import_s_page_wait_for_no_load(node, scratch_dsn, monkeypatch):  # noqa: F811
    """The first dump of a node fed by slices locks MusicBrainz's artists while
    it copies them; a provider's search and the waiting room's key read the
    credit by its words meanwhile."""
    from concurrent.futures import ThreadPoolExecutor
    import psycopg2
    from lastfm_history import name_key as waiting_key
    from mb_dump_load import MB_LOAD_LOCK_KEY
    from routers.player import _credit_alts
    Slices(node, scratch_dsn, monkeypatch)
    with _cur(node) as cur:
        _dump_rows(cur)
    assert waiting_key("Boy Meets Girl") == "boy meets girl" and "Boy" not in _credit_alts("Boy Meets Girl")
    load = psycopg2.connect(scratch_dsn)
    with ThreadPoolExecutor(1) as pool:
        try:
            with load.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
                cur.execute("LOCK TABLE mb_artist IN ACCESS EXCLUSIVE MODE")
            assert pool.submit(waiting_key, "Boy Meets Girl").result(20) == "boy"
            assert "Boy" in pool.submit(_credit_alts, "Boy Meets Girl").result(20)
        finally:
            load.close()
