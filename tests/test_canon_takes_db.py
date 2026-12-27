"""Which take of a song a file holds, whose it is, and which album it makes
(CANON-MEND-3, 2026-12-25): a concert is not the studio album whose songs it
plays, nor an album's demos or instrumentals the album; a tribute act is not
the band; of two tracks that carry one recording the exactly titled holds it.
Whatever came first, and on a node with the dump as on one that asks
MusicBrainz.

On a real PostgreSQL built from the migrations, MusicBrainz's rows and its
answers made up (mb_fakes); skipped without a cluster."""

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

from mb_fakes import FakeMusicBrainz, Slice, dump_fed, drain, gid, record, slice_fed  # noqa: E402
from tests.test_copy_removal_db import library  # noqa: E402,F401

SONGS = ["Overture", "Harbour", "Night Bus", "Wheat", "Tin Roof", "Nadia", "Salt", "Kingfisher", "Last Bus", "Low Water"]
STUDIO = [(t, 180 + 11 * i) for i, t in enumerate(SONGS)]
CONCERT = [(t, sec + d) for (t, sec), d in zip(STUDIO, (31, 12, 44, 19, 27, 61, 14, 38, 22, 90))]
CONCERT_2 = [(t, sec + d) for (t, sec), d in zip(STUDIO, (55, 26, 80, 33, 41, 20, 35, 70, 15, 47))]
BAND = "Oak Assembly"
ORDERS = ("one scan", "the second first", "the first first")


def said(songs, word: str) -> list:
    return [(f"{t} ({word})", sec) for t, sec in songs]


def off(songs, *by) -> list:
    return [(t, sec + d) for (t, sec), d in zip(songs, by * len(songs) if len(by) == 1 else by)]


class Node:
    """A node with the dump, or one fed by slices of the same rows, whose
    questions MusicBrainz answers."""

    def __init__(self, conn, fake):
        self.cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        self.mb = Slice(conn.cursor())
        self.fake = fake                # None: the dump
        self._credits: dict = {}

    def by(self, *names) -> int:
        """The credit of one artist or several, MusicBrainz's row of each made once."""
        for n in names:
            if n not in self._credits:
                self._credits[n] = self.mb.artist(gid(f"artist {n}"), n)
        if names not in self._credits:
            self._credits[names] = self.mb.credit(*[(self._credits[n], n) for n in names])
        return self._credits[names]

    def bring(self, artist: str, album: str, songs, year: int = 2004, album_artist: str = None, tagged: bool = True,
              folder: str = None) -> None:
        """A folder of files, scanned. A song: (title, seconds) or (title, seconds, its own artist). Not
        `tagged`: loose files under the artist's name, no album and no number in them. `folder`: not the album's name."""
        import scanner
        from config import settings
        root = f"{settings.music_library_path}/{artist}" + (f"/{folder or album}" if tagged else "")
        scanner.import_metadata([(root, {
            "file_path": f"{root}/{n:02d}.flac", "title": s[0], "artist": s[2] if len(s) > 2 else artist,
            "album_artist": album_artist or artist, "album": album if tagged else None, "year": year, "date": str(year), "track_number": n if tagged else None, "disc_number": 1,
            "track_total": None, "disc_total": None, "duration_seconds": s[1], "file_format": "FLAC",
            "is_lossless": True, "sample_rate": 44100, "bit_depth": 16, "barcode": None})
            for n, s in enumerate(songs, 1)], sink=scanner.LOCAL_FILES, stats={})

    def canon(self) -> None:
        """The passes until nothing is asked any more."""
        from canon import content
        if self.fake:
            self._answers()
        for _ in range(8):
            st = content.canonicalize_pending()
            content.distill_album_residue(dry_run=False)
            if not self.fake or not drain() and not st.get("waiting"):
                return
        raise AssertionError("the pass still waits after eight rounds")

    def whole_pass(self) -> None:
        self.cur.execute("UPDATE artists SET last_mb_sync = NULL")
        self.canon()

    def arrive(self, order: str, first, second) -> None:
        """Two folders in one scan or a day apart, and a whole pass later."""
        for bring in (second, first) if order == "the second first" else (first, second):
            bring()
            if order != "one scan":
                self.canon()
        self.canon()
        self.whole_pass()

    def _answers(self) -> None:
        """MusicBrainz's answers, of the rows the slices brought."""
        from desktop.p2p.mb_slice_queries import name_key
        cur, mb = self.cur, self.fake
        cur.execute("""SELECT a.id, a.gid::text AS gid, a.name, array_remove(array_agg(al.name), NULL) AS aliases
                         FROM mb_artist a LEFT JOIN mb_artist_alias al ON al.artist = a.id GROUP BY a.id""")
        artists = {r["id"]: r for r in cur.fetchall()}
        for a in artists.values():
            mb.artist(a["gid"], a["name"], aliases=a["aliases"])
            for n in (a["name"], *a["aliases"]):
                cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (%s, 1) ON CONFLICT DO NOTHING",
                            (name_key(n),))
        credits: dict = {}
        cur.execute("SELECT artist_credit AS c, artist, name, join_phrase FROM mb_artist_credit_name ORDER BY 1, position")
        for r in cur.fetchall():
            a = artists[r["artist"]]
            credits.setdefault(r["c"], []).append({
                "artist": {"id": a["gid"], "name": a["name"], "sort-name": a["name"]},
                "name": r["name"], "joinphrase": r["join_phrase"] or ""})
        cur.execute("""SELECT g.gid::text AS gid, g.name, g.comment, g.artist_credit AS c, min(pt.name) AS kind,
                              array_remove(array_agg(st.name), NULL) AS types
                         FROM mb_release_group g LEFT JOIN mb_release_group_primary_type pt ON pt.id = g.type
                         LEFT JOIN mb_release_group_secondary_type_join j ON j.release_group = g.id
                         LEFT JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type GROUP BY g.id""")
        for g in cur.fetchall():
            mb.release_group(g["gid"], g["name"], credits[g["c"]], primary=g["kind"], secondary=g["types"],
                             disambiguation=g["comment"] or "")
        cur.execute("""SELECT r.id, r.gid::text AS gid, r.name, r.artist_credit AS c, r.status, g.gid::text AS grp
                         FROM mb_release r JOIN mb_release_group g ON g.id = r.release_group""")
        for r in cur.fetchall():
            cur.execute("""SELECT t.name AS title, t.length, x.gid::text AS recording, m.position AS disc, t.position
                             FROM mb_track t JOIN mb_medium m ON m.id = t.medium JOIN mb_recording x ON x.id = t.recording
                            WHERE m.release = %s ORDER BY 4, 5""", (r["id"],))
            mb.release(r["gid"], r["name"], r["grp"], credits[r["c"]], [dict(t) for t in cur.fetchall()],
                       status="Bootleg" if r["status"] == 3 else "Official")

    def albums(self) -> dict:
        """{the tag of a copy: (the title shown, its group, how many of its files have a recording)}"""
        self.cur.execute("""
            SELECT av.raw_title AS tag, al.title, g.name AS grp, count(f.recording_mbid) AS bound
              FROM album_variants av JOIN albums al ON al.id = av.album_id
              JOIN media_files f ON f.album_variant_id = av.id
              LEFT JOIN mb_release_group g ON g.gid = al.musicbrainz_id GROUP BY av.id, al.id, g.id""")
        return {r["tag"]: (r["title"], r["grp"], r["bound"]) for r in self.cur.fetchall()}

    def holders(self) -> dict:
        """{a recording's (name, release): (title, artist) of the track that has its binding}"""
        self.cur.execute("""
            SELECT DISTINCT r.name, rl.name AS release, t.title, ar.name AS artist
              FROM track_mbids tm JOIN mb_recording r ON r.gid = tm.recording_mbid
              JOIN mb_track mt ON mt.recording = r.id JOIN mb_medium md ON md.id = mt.medium
              JOIN mb_release rl ON rl.id = md.release JOIN tracks t ON t.id = tm.track_id
              JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary' JOIN artists ar ON ar.id = ta.artist_id""")
        return {(r["name"], r["release"]): (r["title"], r["artist"]) for r in self.cur.fetchall()}

    def links(self) -> dict:
        """{artist: (his name in MusicBrainz, the tier of the link)}"""
        self.cur.execute("SELECT ar.name, m.name AS mb, am.confidence::text AS tier FROM artist_mbids am "
                         "JOIN artists ar ON ar.id = am.artist_id JOIN mb_artist m ON m.gid = am.mbid")
        return {r["name"]: (r["mb"], r["tier"]) for r in self.cur.fetchall()}


@pytest.fixture(params=("the dump", "slices"))
def node(request, scratch_dsn, monkeypatch, library):  # noqa: F811
    if request.param == "the dump":
        yield from (Node(conn, None) for conn in dump_fed(scratch_dsn, monkeypatch))
        return
    conn, pool, engine = slice_fed(scratch_dsn, monkeypatch)
    import mb_answers
    monkeypatch.setattr(mb_answers, "_wakers", {})
    yield Node(conn, FakeMusicBrainz().install(monkeypatch))
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def studio(node):
    """MusicBrainz has the band's one album."""
    record(node.mb, node.by(BAND), "Tidewater", STUDIO)
    return node


WHOLE = ("Tidewater", "Tidewater", 10)


# -- a concert, demos, a performance, beside the studio album ---------------------

@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("tag, songs", (
    ("Live at the Boiler Room 2019", CONCERT),
    ("Live at the Boiler Room 2019", CONCERT[:9]),
    ("Boiler Room", said(CONCERT, "Live")),
    ("Tidewater (Live)", said(CONCERT, "Live")),
    ("The Kitchen Demos", off(STUDIO[:7], -20, -14, -33, -8, -25, -18, -40)),
    ("Kitchen Tapes", said(off(STUDIO[:7], -20, -14, -33, -8, -25, -18, -40), "Demo")),
    ("Tidewater Instrumentals", off(STUDIO, .3)),
    ("Tidewater Instrumentals", said(off(STUDIO, .3), "Instrumental")),
    ("Tidewater Karaoke", off(STUDIO, .3)),
), ids=("live, by the tag", "live, a song short", "live, by the titles", "live, the album's name", "demos, by the tag",
        "demos, by the titles", "instrumentals, by the tag", "instrumentals, by both", "karaoke"))
def test_another_record_of_the_songs_is_not_the_album(studio, order, tag, songs):
    studio.arrive(order, lambda: studio.bring(BAND, "Tidewater", STUDIO), lambda: studio.bring(BAND, tag, songs, 2019))
    assert studio.albums() == {"Tidewater": WHOLE, tag: (tag, None, 0)}
    assert set(studio.holders().values()) == {(t, BAND) for t in SONGS}


@pytest.mark.parametrize("tag, songs", (("Live at the Boiler Room 2019", CONCERT), ("Boiler Room", said(CONCERT, "Live"))))
def test_a_concert_owned_alone_is_not_the_album_either(studio, tag, songs):
    studio.bring(BAND, tag, songs, 2019)
    studio.canon()
    studio.whole_pass()
    assert studio.albums() == {tag: (tag, None, 0)}


@pytest.mark.parametrize("order", ORDERS)
def test_two_concerts_no_word_tells_keep_their_own_names(studio, order):
    """The place alone names them, and their songs are named as the album's:
    the lengths say no to its group. A song within 25 seconds of the album's
    still takes its recording by the title."""
    def concerts():
        studio.bring(BAND, "Boiler Room 2019", CONCERT, 2019)
        studio.bring(BAND, "Paradiso, Amsterdam", CONCERT_2, 2021)
    studio.arrive(order, lambda: studio.bring(BAND, "Tidewater", STUDIO), concerts)
    got = studio.albums()
    assert got["Tidewater"] == WHOLE
    assert {tag: got[tag][:2] for tag in got if tag != "Tidewater"} == {
        "Boiler Room 2019": ("Boiler Room 2019", None), "Paradiso, Amsterdam": ("Paradiso, Amsterdam", None)}


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("name, songs, kind", (
    ("Live at the Boiler Room 2019", CONCERT, None), ("Live at the Boiler Room 2019", CONCERT, "Bootleg"),
    ("Tidewater Instrumentals", said(STUDIO, "instrumental"), None)))
def test_the_record_musicbrainz_has_takes_its_own_recordings(studio, order, name, songs, kind):
    c = studio.by(BAND)
    if kind:        # a bootleg's group is nobody's album
        group = studio.mb.release_group(gid("group boot"), name, c)
        studio.mb.release(gid("release boot"), name, group, c,
                          [(t, sec * 1000, gid(f"boot/{t}")) for t, sec in songs], status=3)
    else:
        record(studio.mb, c, name, songs)
    studio.arrive(order, lambda: studio.bring(BAND, "Tidewater", STUDIO), lambda: studio.bring(BAND, name, songs, 2019))
    assert studio.albums() == {"Tidewater": WHOLE, name: (name, None if kind else name, 10)}
    held = studio.holders()
    assert {k for k, _ in held.items() if k[1] == name} == {(t, name) for t, _s in songs}


@pytest.mark.parametrize("order", ORDERS)
def test_another_performance_of_a_symphony_is_not_the_one_musicbrainz_has(node, order):
    movements = [(f"Symphony No. 5 in C minor, Op. 67: {m}", sec) for m, sec in (
        ("I. Allegro con brio", 430), ("II. Andante con moto", 590), ("III. Allegro", 320), ("IV. Allegro", 660))]
    record(node.mb, node.by("Kestrel Philharmonic"), "Symphonies 5 (1963)", movements)
    tokyo = "Beethoven 5, live in Tokyo 1977"
    node.arrive(order, lambda: node.bring("Kestrel Philharmonic", "Symphonies 5 (1963)", movements, 1963),
                lambda: node.bring("Kestrel Philharmonic", tokyo, off(movements, 55, 71, 38, -46), 1977))
    assert node.albums() == {"Symphonies 5 (1963)": ("Symphonies 5 (1963)", "Symphonies 5 (1963)", 4), tokyo: (tokyo, None, 0)}


def test_bonus_demos_on_the_album_are_not_its_songs(studio):
    studio.bring(BAND, "Tidewater", STUDIO + said(off(STUDIO, 4), "Demo"))
    studio.canon()
    studio.whole_pass()
    assert studio.albums()["Tidewater"] == WHOLE
    assert set(studio.holders().values()) == {(t, BAND) for t in SONGS}


# -- what the rules must leave alone ------------------------------------------------

@pytest.mark.parametrize("tag", ("Tidewater", "Tidewater (Vinyl, ZL 37.391)", f"{BAND} - Tidewater", "Halo 7: Tidewater"))
def test_the_albums_own_name_needs_no_lengths(studio, tag):
    """A vinyl rip at another speed: every song eleven seconds off and more."""
    studio.bring(BAND, tag, off(STUDIO, 11, 12, 13, 14, 15, 11, 12, 13, 14, 15))
    studio.canon()
    assert studio.albums()[tag][1] == "Tidewater"


@pytest.mark.parametrize("name, tag", ((f"{BAND} IV", "IV"), ("IV", f"{BAND} IV"), ("IV", f"{BAND}: IV")))
def test_the_artists_name_before_the_albums_is_no_other_name(node, name, tag):
    record(node.mb, node.by(BAND), name, STUDIO)
    node.bring(BAND, tag, off(STUDIO, 11, 12, 13, 14, 15, 11, 12, 13, 14, 15))
    node.canon()
    assert node.albums()[tag] == (name, name, 10)


@pytest.mark.parametrize("apart, group", ((.4, "Tidewater"), (4, "Tidewater"), (14, None)))
def test_a_group_of_another_name_stands_on_the_lengths(studio, apart, group):
    """A regional retitle is the album, a record of other takes is not."""
    studio.bring(BAND, "Hochwasser", off(STUDIO, apart))
    studio.canon()
    assert studio.albums()["Hochwasser"][1] == group


@pytest.mark.parametrize("tag, group", (("Live", "An Evening in Bergen"), ("Greatest Hits", "Milestones"), (BAND, "Tidewater")))
def test_the_title_of_one_of_a_groups_releases_is_no_word_for_the_group(node, tag, group):
    """Many records have a release called so: another evening's songs are given no such group, and the step frees them."""
    record(node.mb, node.by(BAND), group, CONCERT, release=tag)
    node.bring(BAND, tag, CONCERT_2)
    node.canon()
    assert node.albums()[tag][:2] == (tag, None)
    _of_before(node, tag, group)
    assert _step(node)["albums_renamed"] == 1 and node.albums()[tag][:2] == (tag, None)


def test_the_title_of_a_release_takes_no_place_of_the_group_the_lengths_say(node):
    """A regional retitle with a bonus song, called as a release of the band's concert is."""
    record(node.mb, node.by(BAND), "Tidewater", STUDIO)
    record(node.mb, node.by(BAND), "Harbour Nights", CONCERT, release="Harbour")
    node.bring(BAND, "Harbour", STUDIO + [("Bonus", 200)])
    node.canon()
    assert node.albums()["Harbour"][1] == "Tidewater"


@pytest.mark.parametrize("name, tag, group", (("Low Ebb", "Hochwasser", None), ("Tidewater", "Tidewater EP", "Tidewater")))
def test_a_group_of_an_unlike_name_needs_lengths_at_all(node, name, tag, group):
    record(node.mb, node.by(BAND), name, [(t, None) for t in SONGS])
    record(node.mb, node.by(BAND), "Another", [("Alder", 201), ("Birch", 212)])
    node.bring(BAND, tag, STUDIO)
    node.canon()
    assert node.albums()[tag][1] == group


SINGS = "…Sings Oak Assembly - Tidewater - Nora's Version"


def _sung_again(node) -> None:
    """A dozen songs, the same "In the Mix" and with no voice: three discs, the second's lengths copied from the first."""
    plain = [(f"{t} (Nora)", 180 + 7 * i) for i, t in enumerate((
        "Harbour Lights at Morning", "Wheat Under a Tin Roof", "Nobody Took the Night Bus", "Kingfisher", "Salt and Low Water",
        "Every Window Facing East", "Seven Gulls", "Overture for a Ferry", "Dancing on the Quay", "My Father's Bicycle",
        "Telephone from Bergen", "Until the Frost"))]
    mixed = [(t.replace(")", ", In the Mix)"), sec) for t, sec in plain]
    c = node.by("Nora Lind")
    record(node.mb, c, SINGS, plain)
    node.cur.execute("SELECT id FROM mb_release WHERE gid = %s", (gid(f"release {SINGS}"),))
    release = node.cur.fetchone()["id"]
    for disc, songs in ((2, mixed), (3, [(t.replace(")", ", Instrumental)"), sec - 40) for t, sec in plain])):
        node.mb.disc(release, disc, None, c, [(t, sec * 1000, gid(f"{disc}/{t}")) for t, sec in songs])
    node.bring("Nora Lind", "... Sings Oak Assembly: Tidewater", off(plain, *(1, 0, 2, -1) * 3)
               + off(mixed, 21, 34, 101, 27, 45, 38, 62, 25, 77, 30, 52, 41))


def test_a_group_half_of_whose_lengths_are_wrong_is_known_by_the_other_half(node):
    """Twelve songs of one release in its order, each of its length, are that release, whatever MusicBrainz has of
    the twelve after them: for the cascade, for the same gate on MusicBrainz's answer, and for the step."""
    from canon import confirm, content, misnamed
    from db_pool import db_query
    _sung_again(node)
    node.canon()
    copy, = db_query(misnamed._COPIES_SQL)
    asked = (copy["artist"], copy["name"], copy["album"], copy["v"], copy["title"])
    assert content.group_of_a_copy(*asked) == gid(f"group {SINGS}")
    assert [confirm._weigh(copy["album"], copy["artist"], rel, copy["v"])["borne_out"]
            for rel in misnamed._releases(copy)] == [True]
    (_title, group, bound), = node.albums().values()
    assert group == SINGS and bound >= 12
    node.whole_pass()
    before = node.albums()
    assert _step(node)["albums_renamed"] == 0 and node.albums() == before


@pytest.mark.parametrize("songs", (
    off(CONCERT, 1, 0, -1, 24, 31, -28, 15, 40, 22, 19),                    # the same evening's order, three alike by chance
    [off(CONCERT, 1)[i] for i in (7, 3, 9, 0)] + off([CONCERT[i] for i in (1, 2, 4, 5, 6, 8)], 33),  # four takes at other places
    off(CONCERT, 25)), ids=("another evening", "another best-of", "other takes"))
def test_a_record_of_a_like_name_needs_its_songs_at_their_lengths_and_places(node, songs):
    record(node.mb, node.by(BAND), "Live at Harbour Hall, Oslo", CONCERT)
    node.bring(BAND, "Live at Harbour Hall, Bergen", songs)
    node.canon()
    assert node.albums()["Live at Harbour Hall, Bergen"][1] is None


@pytest.mark.parametrize("tag, songs", (
    ("Live Through This", STUDIO), ("Tidewater", [("Live and Let Die", 193), ("The Way I Live", 244), ("Live Forever", 281)]),
    ("Demolition", STUDIO), ("Acoustic Ladyland", STUDIO)))
def test_a_word_that_is_only_a_word_is_no_version(node, tag, songs):
    record(node.mb, node.by(BAND), tag, songs)
    node.bring(BAND, tag, off(songs, 12))
    node.canon()
    assert node.albums()[tag] == (tag, tag, len(songs))


@pytest.mark.parametrize("where", ("comment", "type", "nowhere"))
@pytest.mark.parametrize("apart", (1.2, 8))
def test_musicbrainz_need_not_say_live_in_the_title(node, where, apart):
    """It says so in the recording's comment or the group's type — or not at
    all: a take of the file's own length is the file's."""
    c = node.by(BAND)
    record(node.mb, c, "Boiler Room", CONCERT)
    if where == "comment":
        node.cur.execute("UPDATE mb_recording SET comment = 'live, 2019-09-22: Boiler Room'")
    elif where == "type":
        node.cur.execute("INSERT INTO mb_release_group_secondary_type (id, name) VALUES (6, 'Live') ON CONFLICT DO NOTHING")
        node.cur.execute("INSERT INTO mb_release_group_secondary_type_join (release_group, secondary_type) "
                         "SELECT id, 6 FROM mb_release_group")
    node.bring(BAND, "Boiler Room", said(off(CONCERT, apart), "Live"), 2019)
    node.canon()
    bound = where != "nowhere" or apart < 2
    assert node.albums()["Boiler Room"] == ("Boiler Room", "Boiler Room" if bound else None, 10 if bound else 0)


@pytest.mark.parametrize("word, by", (("live", (4,)), ("live", (3, 4, 5, 3.5, 6, -3, 4, 5, 3, 4)), ("live", None),
                                      ("instrumental", (.2,))), ids=("4 s", "3 to 6 s", "no lengths", "instrumentals"))
@pytest.mark.parametrize("beside", (False, True), ids=("alone", "the album beside"))
def test_what_musicbrainz_calls_all_the_songs_of_a_record_the_files_need_not(studio, word, by, beside):
    """Its every song is "(live)" in MusicBrainz and in no tag: the album's own
    name says which record it is. Never the studio's recordings, nor none."""
    songs = said(CONCERT, word)
    record(studio.mb, studio.by(BAND), "Under a Red Sky", [(t, sec if by else None) for t, sec in songs])
    if beside:
        studio.bring(BAND, "Tidewater", STUDIO)
    studio.bring(BAND, "Under a Red Sky", off(CONCERT, *(by or (.3,))))
    studio.canon()
    studio.whole_pass()
    title, group, _bound = studio.albums()["Under a Red Sky"]
    assert (title, group) == ("Under a Red Sky", "Under a Red Sky")
    held = {k for k in studio.holders() if k[1] == "Under a Red Sky"}
    if by:
        assert held == {(t, "Under a Red Sky") for t, _s in songs}
    if beside:
        assert studio.albums()["Tidewater"] == WHOLE


@pytest.mark.parametrize("artist, tag, theirs", (
    ("Kestrel Philharmonic", "Piano Concert in A minor", "Piano Concerto in A minor"),
    ("Kestrel Philharmonic", "Violin Concert 1", "Violin Concerto 1"),
    ("Live", "Live - Copper Coast", "Copper Coast")))
def test_a_misspelt_concerto_and_a_band_called_live_name_no_concert(node, artist, tag, theirs):
    songs = [("I. Allegro molto moderato", 790), ("II. Adagio", 402), ("III. Allegro moderato e marcato", 640)]
    record(node.mb, node.by(artist), theirs, songs)
    node.bring(artist, tag, off(songs, 4, 5, 6))
    node.canon()
    assert node.albums()[tag] == (theirs, theirs, 3)


@pytest.mark.parametrize("tag, bound", (("The Best Acoustic Album in the World", 1), ("Acoustic Sessions", 0)))
def test_a_samplers_boast_is_no_version(studio, tag, bound):
    record(studio.mb, studio.by("Somebody"), "Else", [("Alder", 201), ("Birch", 212)])
    studio.bring("Various", tag, [("Harbour", 195, BAND), ("Stone", 150, "Somebody")], album_artist="Various Artists")
    studio.canon()
    assert studio.albums()[tag][2] == bound


def test_an_unplugged_song_is_an_acoustic_and_a_live_one(node):
    lights, bus = "Harbour Lights at Low Water", "The Last Night Bus to Kingfisher Row"
    record(node.mb, node.by(BAND), "Harbour Lights", [(f"{lights} (acoustic)", 233), (f"{bus} (live)", 251), ("Wheat", 205)])
    node.bring(BAND, "Harbour Lights", [(f"{lights} (Unplugged)", 237), (f"{bus} (Unplugged)", 255), ("Wheat", 205)])
    node.canon()
    assert node.albums()["Harbour Lights"] == ("Harbour Lights", "Harbour Lights", 3)


@pytest.mark.parametrize("tag", ("Tidewater (Deluxe Edition)", "Tidewater (Deluxe Edition) [Disc 2: Live at the Boiler Room]"))
def test_the_disc_alone_may_say_live(studio, tag):
    """The deluxe's second disc: MusicBrainz names the concert on the disc."""
    c = studio.by(BAND)
    studio.cur.execute("SELECT id FROM mb_release_group")
    deluxe = studio.mb.release(gid("release deluxe"), "Tidewater", studio.cur.fetchone()["id"], c,
                               [(t, sec * 1000, gid(f"Tidewater/{t}")) for t, sec in STUDIO])
    studio.mb.disc(deluxe, 2, "Live at the Boiler Room", c, [(t, sec * 1000, gid(f"boiler/{t}")) for t, sec in CONCERT])
    studio.bring(BAND, "Tidewater", STUDIO)
    studio.bring(BAND, tag, said(off(CONCERT, 4), "Live"))
    studio.canon()
    got = studio.albums()
    assert (got["Tidewater"], got[tag][2]) == (WHOLE, 10)
    assert {k for k in studio.holders()} >= {(t, "Tidewater") for t, _s in CONCERT}
    studio.cur.execute("SELECT count(*) AS n FROM track_mbids WHERE recording_mbid = ANY(%s::uuid[])",
                       ([gid(f"boiler/{t}") for t, _s in CONCERT],))
    assert studio.cur.fetchone()["n"] == 10


@pytest.mark.parametrize("disc", (None, "Live at the Boiler Room"))
def test_an_edition_of_the_album_is_its_edition_and_a_live_one_is_not(studio, disc):
    """Neither copy verifies by itself, and an edition takes its neighbour's
    group — on a node without the dump only once most of its songs match. The
    live one too where a disc of the group is a concert."""
    if disc:
        studio.cur.execute("SELECT id FROM mb_release")
        studio.mb.disc(studio.cur.fetchone()["id"], 2, disc, studio.by(BAND), [("Encore", 400000, gid("encore"))])
    studio.bring(BAND, "Tidewater", STUDIO)
    studio.bring(BAND, "Tidewater (Deluxe Edition)", off(STUDIO[:3], 4) + [(f"Sketch {i}", 90 + i) for i in range(6)])
    studio.bring(BAND, "Tidewater (Live)", off(STUDIO[:3], 4) + [(f"Encore {i}", 90 + i) for i in range(6)])
    studio.canon()
    got = studio.albums()
    assert (got["Tidewater (Deluxe Edition)"][1], got["Tidewater (Live)"][1]) == (
        None if studio.fake else "Tidewater", "Tidewater" if disc and not studio.fake else None)


@pytest.mark.parametrize("release, group", (("Tidewater", None), ("Tidewater Instrumentals", "Tidewater")))
def test_files_no_title_names_are_the_songs_only_by_their_voices(studio, release, group):
    """Untitled files as long as the songs, under a tag of instrumentals: the
    positional tier reads lengths alone, and an instrumental lasts as long."""
    if group:       # the album's group has them
        c = studio.by(BAND)
        studio.cur.execute("SELECT id FROM mb_release_group")
        studio.mb.release(gid("release instr"), release, studio.cur.fetchone()["id"], c,
                          [(t, sec * 1000 + 3000, gid(f"instr/{t}")) for t, sec in STUDIO])
    record(studio.mb, studio.by(BAND), "Another", [("Alder", 201), ("Birch", 212)])
    studio.bring(BAND, "Another", [("Alder", 201), ("Birch", 212)])
    studio.bring(BAND, "Tidewater Instrumentals", [(f"Track {n:02d}", sec + (3.2 if group else .2)) for n, (_t, sec) in enumerate(STUDIO, 1)])
    studio.canon()
    studio.whole_pass()
    [(_title, got, bound)] = [v for tag, v in studio.albums().items() if tag != "Another"]
    assert (got, bound) == (group, 10 if group else 0)


# -- what is read of MusicBrainz, and for whom ---------------------------------------

@pytest.fixture
def boiler_room(studio):
    """MusicBrainz has the band's concert too, and calls it live by its group's type alone."""
    group = record(studio.mb, studio.by(BAND), "Boiler Room", CONCERT)
    studio.cur.execute("INSERT INTO mb_release_group_secondary_type (id, name) VALUES (6, 'Live') ON CONFLICT DO NOTHING")
    studio.cur.execute("INSERT INTO mb_release_group_secondary_type_join (release_group, secondary_type) "
                       "SELECT id, 6 FROM mb_release_group WHERE gid = %s", (group,))
    studio.bring(BAND, "Tidewater", STUDIO)
    return studio


def test_the_releases_are_read_for_the_files_asked_alone(boiler_room):
    """The concert's files claim a version, so what the releases say of every
    recording is read for them, and not where the studio album alone is asked."""
    from canon import content
    from db_pool import transaction
    node = boiler_room
    node.bring(BAND, "Boiler Room (Live)", off(CONCERT, 4))
    node.cur.execute("SELECT av.raw_title AS tag, av.album_id::text AS id FROM album_variants av")
    albums = {r["tag"]: r["id"] for r in node.cur.fetchall()}
    node.cur.execute("SELECT id::text AS id FROM artists WHERE name = %s", (BAND,))
    artist = node.cur.fetchone()["id"]

    def said(asked) -> set:
        with transaction(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            content._load_recs(cur, [gid(f"artist {BAND}")], artist, asked)
            cur.execute("SELECT DISTINCT rl.name, r.says FROM _recs r JOIN mb_track mt ON mt.recording = r.id "
                        "JOIN mb_medium md ON md.id = mt.medium JOIN mb_release rl ON rl.id = md.release")
            got = {(r["name"], r["says"]) for r in cur.fetchall()}
            cur.execute(content._RECS_DROP)
        return got

    assert said(None) == said([albums["Boiler Room (Live)"]]) == {("Boiler Room", 1), ("Tidewater", 0)}
    assert said([albums["Tidewater"]]) == {("Boiler Room", 0), ("Tidewater", 0)}


def test_the_other_roads_hear_the_releases_of_a_concert(boiler_room):
    """A copy asked alone (canon.misnamed) and loose songs, four seconds from takes only the group's type calls live."""
    from canon import content
    node = boiler_room
    node.bring(BAND, "Boiler Room (Live)", off(CONCERT, 4))
    node.cur.execute("SELECT av.id AS v, av.album_id::text AS album, aa.artist_id::text AS artist FROM album_variants av "
                     "JOIN album_artists aa ON aa.album_id = av.album_id WHERE av.raw_title = 'Boiler Room (Live)'")
    c = node.cur.fetchone()
    assert content.group_of_a_copy(c["artist"], BAND, c["album"], c["v"], "Boiler Room (Live)") == gid("group Boiler Room")
    node.bring(BAND, None, said(off(CONCERT[:3], 5), "Live"), tagged=False)
    node.canon()
    node.cur.execute("SELECT t.title, f.recording_mbid::text AS rec FROM media_files f JOIN tracks t ON t.id = f.track_id "
                     "WHERE f.track_number IS NULL")
    assert {r["title"]: r["rec"] for r in node.cur.fetchall()} == {f"{t} (Live)": gid(f"Boiler Room/{t}") for t, _s in CONCERT[:3]}


def test_a_concert_under_a_name_near_the_bands_hears_the_releases_too(boiler_room):
    """The files name a line-up of its own as their artist, the band as the
    album's: the residue's album, and no file of the band's claims a version."""
    if boiler_room.fake:
        pytest.skip("MusicBrainz credits the band, not the line-up")
    boiler_room.bring(f"{BAND} Quartet", "Boiler Room", said(off(CONCERT, 4), "Live"), album_artist=BAND)
    boiler_room.canon()
    assert boiler_room.albums()["Boiler Room"][:2] == ("Boiler Room", "Boiler Room")


def test_a_claim_is_read_as_its_pattern_reads_it(scratch_dsn):
    """Letters stand before a pattern, and the function of the numbers behind
    one: neither may turn a title away."""
    from canon import content, versions
    titles = [f"{a}{w}{b}" for w in ("Live", "live at", "Concert", "in concert", "Demo", "DEMOS", "Acoustic", "Karaoke", "Instrumental",
                                     "instrumentals", "A Cappella", "a-capella", "acappella", "Accapella", "Unplugged", "Capable", "Alive")
              for a in ("", "Harbour ", "Harbour (", "Harbour - ", "Harbour_", "[")
              for b in ("", ")", " Version", " 1988", "_", "] x", " (Harbour)")]
    titles += ["Op. 8", "RV 315", "No. 14", "Suite: II. Largo", "II.", "ii. Largo", "İ. Largo", "xx.", "Mix", "3. Allegro", "Harbour: 3. Allegro",
               "iv", "Harbour", "?", "", "Vivaldi. Spring", "１４", "K. 331", "Vol.IV."]
    plain = " | ".join(f"CASE WHEN lower(t) ~ '{pattern}' THEN {bit} ELSE 0 END" for bit, _letters, pattern in versions._CLAIMS)
    with psycopg2.connect(scratch_dsn) as conn, conn.cursor() as cur:
        cur.execute(f"""SELECT t FROM unnest(%s::text[]) t
                         WHERE {versions.claims('t')} <> CASE WHEN {versions._has('t', versions.ANY)} THEN {plain} ELSE 0 END
                            OR {versions.says('t')} <> {versions.says('t', '63')}
                            OR {versions.says('t')} & 9 <> {versions.says('t', '9')}
                            OR {content._numbers('t')} IS DISTINCT FROM title_numbers(t)""", (titles,))
        assert cur.fetchall() == []
        cur.execute(f"SELECT count(DISTINCT {versions.claims('t')}), count(DISTINCT {content._numbers('t')}) FROM unnest(%s::text[]) t", (titles,))
        assert cur.fetchone() > (5, 5)
    conn.close()


# -- a tribute act, a misspelt name -------------------------------------------------

GULLS = [("Copper Wire", 204), ("Gravel", 187), ("Marmalade Sky", 251), ("Ninety Doors", 222),
         ("Sundial", 263), ("Pepper Tree", 198), ("Cold Tap", 176), ("Brass Key", 241)]
COVERS = off(GULLS, 5, -7, 9, 3, -12, 6, 8, -4)
GOATS = "The Mountain Goats"


@pytest.fixture
def gulls(node):
    """MusicBrainz has the band's album, and a duet of theirs on another's."""
    record(node.mb, node.by(GOATS), "Seven Gulls", GULLS)
    record(node.mb, node.by("Ann Rowe", GOATS), "Together", [("Our Song", 233), ("My Song", 201), ("Your Song", 214)])
    record(node.mb, node.by("Ann Rowe"), "Alone", [("Her Song", 187), ("His Song", 203)])
    return node


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("act, songs", (
    ("Mountain Goats Tribute Band", COVERS), ("Mountain Goats Karaoke", GULLS), ("The Mountain Goats Tribute", GULLS),
    ("Mountain Goats Gold", COVERS), ("The Real Mountain Goats", COVERS)))
def test_an_act_that_plays_the_bands_songs_is_not_the_band(gulls, order, act, songs):
    """Nor are the guests of another's record the act."""
    def band():
        gulls.bring(GOATS, "Seven Gulls", GULLS, 2002)
        gulls.bring("Ann Rowe", "Alone", [("Her Song", 187), ("His Song", 203)])
        gulls.bring("Ann Rowe", "Together", [("Our Song", 233), ("My Song", 201), ("Your Song", 214)], 2004)
    gulls.arrive(order, band, lambda: gulls.bring(act, "A Night of Their Songs", songs, 2015))
    got = gulls.albums()
    assert got["A Night of Their Songs"] == ("A Night of Their Songs", None, 0)
    assert got["Seven Gulls"] == ("Seven Gulls", "Seven Gulls", 8)
    assert gulls.links() == {GOATS: (GOATS, "overlap_verified"), "Ann Rowe": ("Ann Rowe", "overlap_verified")}
    gulls.cur.execute("""SELECT DISTINCT ar.name FROM track_artists ta JOIN tracks t ON t.id = ta.track_id
                           JOIN artists ar ON ar.id = ta.artist_id WHERE ta.role = 'featured' AND t.title LIKE '%% Song'""")
    assert [r["name"] for r in gulls.cur.fetchall()] == [GOATS]


@pytest.mark.parametrize("order", ORDERS)
def test_a_tribute_that_plays_the_album_under_its_title_is_not_the_band(gulls, order):
    """The album's title and a song of it name a misspelt band, never an act
    that says whose songs it plays."""
    gulls.arrive(order, lambda: gulls.bring(GOATS, "Seven Gulls", GULLS, 2002),
                 lambda: gulls.bring("The Mountain Goats Tribute", "Seven Gulls", COVERS, 2015))
    gulls.cur.execute("""SELECT ar.name, count(f.recording_mbid) AS bound FROM media_files f
                           JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                           JOIN artists ar ON ar.id = ta.artist_id GROUP BY ar.id""")
    assert {r["name"]: r["bound"] for r in gulls.cur.fetchall()} == {GOATS: 8, "The Mountain Goats Tribute": 0}
    assert gulls.links() == {GOATS: (GOATS, "overlap_verified")}


def test_a_tributes_verified_link_of_an_older_release_is_the_bands_to_take(gulls):
    act = "The Mountain Goats Tribute"
    gulls.bring(act, "A Night of Their Songs", COVERS, 2015)
    gulls.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                      (gid(f"artist {GOATS}"), _id(act)))
    gulls.canon()
    assert gulls.links() == {act: (GOATS, "name_fuzzy")}
    gulls.bring(GOATS, "Seven Gulls", GULLS, 2002)
    gulls.canon()
    assert gulls.links() == {GOATS: (GOATS, "overlap_verified")}


@pytest.mark.parametrize("theirs, mine", (("Oak France Transit", "Oak-France-Transit"), ("Dr. Elm", "Dr Elm"),
                                          ("Oak, Elm & Ash", "Oak Elm & Ash"), ("OAK Unit", "O.A.K. Unit")))
def test_a_name_spelt_with_other_marks_is_the_name(node, theirs, mine):
    """Not one near it, which would need the lengths."""
    if node.fake and mine == "O.A.K. Unit":
        pytest.skip("no candidate on a node without the dump")
    record(node.mb, node.by(theirs), "Tidewater", STUDIO)
    node.bring(mine, "Tidewater", off(STUDIO, 5))
    node.canon()
    assert node.albums()["Tidewater"] == WHOLE
    assert list(node.links().values()) == [(theirs, "overlap_verified")]


@pytest.mark.parametrize("timed", (True, False))
def test_a_name_only_near_lifts_no_album_the_lengths_do_not_prove(node, timed):
    """His loose files are the band's own-titled album by the names of the songs."""
    record(node.mb, node.by(GOATS), GOATS, [(t, sec if timed else None) for t, sec in GULLS])
    node.bring("The Montain Goats", None, off(GULLS, .4), tagged=False)
    node.canon()
    node.cur.execute("""SELECT DISTINCT al.loose, g.name FROM media_files f JOIN album_variants v ON v.id = f.album_variant_id
                          JOIN albums al ON al.id = v.album_id LEFT JOIN mb_release_group g ON g.gid = al.musicbrainz_id""")
    assert [tuple(r.values()) for r in node.cur.fetchall()] == [(False, GOATS) if timed else (True, None)]


def test_a_namesake_does_not_take_the_artist_by_one_song(node):
    """A rip at another speed: of its songs' recordings only a namesake's one
    is near a length. Whose songs they are, all of them said."""
    record(node.mb, node.by(BAND), "Tidewater", STUDIO)
    namesake = node.mb.credit((node.mb.artist(gid("namesake"), BAND), BAND))
    record(node.mb, namesake, "Harbour", [("Harbour", 191 * .74 + 1), ("Quay", 200)], primary="Single")
    node.bring(BAND, "Tidewater", [(t, round(sec * .74, 1)) for t, sec in STUDIO])
    node.canon()
    node.cur.execute("SELECT mbid::text FROM artist_mbids WHERE confidence = 'overlap_verified'")
    assert [r["mbid"] for r in node.cur.fetchall()] == [gid(f"artist {BAND}")]
    assert node.albums()["Tidewater"][1] == "Tidewater"


def _beside(node, name: str = BAND, tier: str = "phantom") -> str:
    """The band with its album and a tape nobody lists; and as a canon of before left it, another MBID on it: a namesake's,
    or another line-up's."""
    record(node.mb, node.by(BAND), "Tidewater", STUDIO)
    other = node.mb.artist(gid("the other"), name)
    record(node.mb, node.mb.credit((other, name)), "Far Fields", [("Barley", 201), ("Rye", 222)])
    node.bring(BAND, "Tidewater", STUDIO)
    node.bring(BAND, "Kitchen Tape", [("Kettle", 77), ("Spoon", 93)])
    node.canon()
    node.cur.execute("INSERT INTO artist_mbids (artist_id, mbid, confidence) SELECT id, %s, %s FROM artists", (gid("the other"), tier))
    node.cur.execute("UPDATE album_artists SET mbid = %s", (gid("the other"),))
    node.cur.execute("UPDATE artists SET last_album_sync = now()")
    return gid("the other")


def _his(node) -> tuple:
    """(his name, his MBIDs, the MBIDs on his albums, whether his shelf is due)"""
    node.cur.execute("""SELECT a.name, array(SELECT mbid::text FROM artist_mbids m WHERE m.artist_id = a.id ORDER BY 1) AS his,
                               array(SELECT DISTINCT mbid::text FROM album_artists l WHERE l.artist_id = a.id) AS albums,
                               a.last_album_sync IS NULL AS due
                          FROM artists a WHERE EXISTS (SELECT 1 FROM track_artists t WHERE t.artist_id = a.id)""")
    (row,) = node.cur.fetchall()
    return row["name"], set(row["his"]), set(row["albums"]) - {None}, row["due"]


@pytest.mark.parametrize("tier", ("phantom", "overlap_verified", "name_exact", "user", "ai"))
def test_an_mbid_nothing_on_his_files_is_goes(node, tier):
    """Not one a person gave, or the AI canon; nor where a song's credit may be on a slice that is not here."""
    band, other = gid(f"artist {BAND}"), _beside(node, tier=tier)
    node.whole_pass()
    if node.fake or tier in ("user", "ai"):
        assert _his(node)[1] == {band, other}
        return
    assert _his(node) == (BAND, {band}, {band}, True)
    before = node.albums()
    node.cur.execute("UPDATE artists SET last_album_sync = now()")
    node.whole_pass()
    assert _his(node) == (BAND, {band}, {band}, False) and node.albums() == before


def test_the_record_of_an_mbid_that_went_is_not_one_he_lacks(node):
    from discography import sync_artist_discography
    if node.fake:
        pytest.skip("there it stays")
    _beside(node)
    record(node.mb, node.by(BAND), "Low Water", REELS)

    def lacks() -> set:
        node.cur.execute("SELECT id::text AS id, name FROM artists")
        sync_artist_discography(*node.cur.fetchone().values())
        node.cur.execute("SELECT title FROM albums al WHERE NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)")
        return {r["title"] for r in node.cur.fetchall()}
    assert lacks() == {"Low Water", "Far Fields"}
    node.whole_pass()
    assert lacks() == {"Low Water"}


@pytest.mark.parametrize("theirs", ("an album", "a song"))
def test_an_artist_of_two_bands_records_keeps_both(node, theirs):
    band, other = gid(f"artist {BAND}"), _beside(node)
    if theirs == "an album":
        node.bring(BAND, "Far Fields", [("Barley", 201), ("Rye", 222)], 1988)
    else:
        node.bring(BAND, "Samples of Grain", [("Rye", 222), ("Oats", 199), ("Millet", 187)], 1988)
        node.cur.execute("UPDATE media_files SET recording_mbid = %s WHERE track_id IN (SELECT id FROM tracks WHERE title = 'Rye')",
                         (gid("Far Fields/Rye"),))
    node.whole_pass()
    assert _his(node)[1] == {band, other}


def test_where_nothing_says_which_of_two_he_is_both_stay(node):
    band, other = gid(f"artist {BAND}"), _beside(node)
    node.cur.execute("DELETE FROM track_mbids")
    node.cur.execute("UPDATE media_files SET recording_mbid = NULL")
    node.cur.execute("UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL")
    from canon import content
    assert content.drop_silent_mbids() == 0 and _his(node)[1] == {band, other}


def test_the_step_leaves_it_to_his_pass(node):
    """Which asks the tiers that find an album by the MBIDs he has. No track's
    id hangs on it, nor what he is called."""
    import db_migrate
    from canon import content
    band, other = gid(f"artist {BAND}"), _beside(node, "The Quay Trio")
    held = "SELECT f.id, f.track_id::text AS track FROM media_files f ORDER BY 1"
    node.cur.execute(held)
    before = node.cur.fetchall()
    assert db_migrate._name_cards()["woken"] == (0 if node.fake else 1) and _his(node)[1] == {band, other}
    content.distill_album_residue(dry_run=False)        # with no pass over him
    assert _his(node)[1] == {band, other}
    node.canon()
    assert _his(node)[:2] == (BAND, {band, other} if node.fake else {band})
    node.cur.execute(held)
    assert node.cur.fetchall() == before
    assert db_migrate._name_cards()["woken"] == 0


FAR = [("Barley", 201), ("Rye", 222), ("Oat Song", 187), ("Millet", 263), ("Spelt", 305), ("Sorghum", 174), ("Buckwheat", 241), ("Maize", 219)]


def _far(node, name: str = BAND) -> int:
    """The other of the name, with a record; their credit."""
    credit = node.mb.credit((node.mb.artist(gid("the other"), name), name))
    record(node.mb, credit, "Far Fields", FAR)
    return credit


@pytest.mark.parametrize("by", ("the positional tier", "the residue", "an album still arriving"))
@pytest.mark.parametrize("when", ("a stub of before", "the step at the start"))
def test_an_mbid_waits_for_the_tiers_that_find_an_album_by_it(node, by, when):
    """They look among the records of the MBIDs he has: for an album in another
    tongue, which its lengths alone name, and for one of a line-up of another
    name with a song at a length of its own."""
    import db_migrate
    from canon import content
    from uuid_utils import artist_uuid
    if node.fake:
        pytest.skip("there it stays")
    record(node.mb, node.by(BAND), "Tidewater", STUDIO)
    _far(node, "The Quay Trio" if by == "the residue" else BAND)
    weite = [(t, sec + 60 * (t == "Millet")) if by == "the residue" else (f"Feld {i}", sec) for i, (t, sec) in enumerate(FAR, 1)]
    if when == "the step at the start":
        node.bring(BAND, "Tidewater", STUDIO)
        node.canon()
    else:
        node.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (str(artist_uuid(BAND)), BAND))
    node.cur.execute("INSERT INTO artist_mbids (artist_id, mbid, confidence) SELECT id, %s, 'phantom' FROM artists", (gid("the other"),))
    if when == "a stub of before":
        node.bring(BAND, "Tidewater", STUDIO)
    node.bring(BAND, "Weite Felder", weite[:5] if by == "an album still arriving" else weite)
    if by == "an album still arriving":
        node.cur.execute("UPDATE media_files SET track_total = 8 WHERE raw_album = 'Weite Felder'")
    if when == "the step at the start":
        node.cur.execute("UPDATE artists SET last_mb_sync = now()")
        db_migrate._name_cards()
    if by == "an album still arriving":
        content.canonicalize_pending(take_arriving=False)
        content.distill_album_residue(dry_run=False, take_arriving=False)
        assert gid("the other") in _his(node)[1]
        node.bring(BAND, "Weite Felder", weite)
    node.canon()
    node.cur.execute("SELECT DISTINCT f.raw_album AS tag, g.name FROM media_files f JOIN album_variants v ON v.id = f.album_variant_id "
                     "JOIN albums al ON al.id = v.album_id LEFT JOIN mb_release_group g ON g.gid = al.musicbrainz_id")
    assert {r["tag"]: r["name"] for r in node.cur.fetchall()} == {"Tidewater": "Tidewater", "Weite Felder": "Far Fields"}
    node.whole_pass()
    assert _his(node)[1] == {gid(f"artist {BAND}"), gid("the other")}


def test_an_album_with_neither_group_nor_recording_says_nobody(node):
    """Its titles are a namesake's, every one at another length: he had the
    namesake's MBID for it at each pass, and lost it again."""
    from canon import content
    record(node.mb, node.by(BAND), "Tidewater", STUDIO)
    _far(node)
    node.bring(BAND, "Tidewater", STUDIO)
    node.bring(BAND, "Kitchen Tapes", off(FAR[:6], 70) + [("Kettle", 77), ("Spoon", 93)], 1988)
    given = set()
    drop = content.drop_silent_mbids

    def seen(*a, **kw):
        given.update(_his(node)[1])
        return drop(*a, **kw)
    content.drop_silent_mbids = seen
    try:
        for _ in range(2):
            node.whole_pass()
    finally:
        content.drop_silent_mbids = drop
    assert given == {gid(f"artist {BAND}")} and _his(node)[2] == given


def test_a_record_he_was_heard_on_keeps_its_mbid(node):
    """Streamed, or in an imported history: no file of it is here."""
    from discography import sync_artist_discography
    if node.fake:
        pytest.skip("there it stays")
    band, other = gid(f"artist {BAND}"), _beside(node)
    node.cur.execute("SELECT id::text AS id, name FROM artists")
    sync_artist_discography(*node.cur.fetchone().values())
    listen = """INSERT INTO listening_history (track_id, started_at, completed, skipped)
                SELECT s.track_id, now(), %s, %s FROM album_tracks s JOIN albums al ON al.id = s.album_id WHERE al.title = 'Far Fields' LIMIT 1"""
    node.cur.execute(listen, (True, False))
    node.whole_pass()
    assert _his(node)[1] == {band, other}
    node.cur.execute("UPDATE listening_history SET completed = FALSE")
    node.whole_pass()
    assert _his(node)[1] == {band}


def test_an_mbid_he_is_a_guest_under_stays(node):
    """Her own record is one's, the song she sings on is credited to the other."""
    if node.fake:
        pytest.skip("there it stays")
    record(node.mb, node.by("Nora Quill"), "Salt Hours", FAR)
    guest = node.mb.artist(gid("the other"), "Nora Quill")
    band = node.by(BAND)
    duo = node.mb.credit((node._credits[BAND], BAND), (guest, "Nora Quill"))
    group = node.mb.release_group(gid("group Tidewater"), "Tidewater", band)
    node.mb.release(gid("release Tidewater"), "Tidewater", group, band,
                    [(t, sec * 1000, gid(f"Tidewater/{t}"), *((duo,) if t == "Wheat" else ())) for t, sec in STUDIO])
    node.bring("Nora Quill", "Salt Hours", FAR)
    node.bring(BAND, "Tidewater", [(t, sec, f"{BAND} feat. Nora Quill") if t == "Wheat" else (t, sec) for t, sec in STUDIO], album_artist=BAND)
    node.canon()
    node.cur.execute("INSERT INTO artist_mbids (artist_id, mbid, confidence) SELECT id, %s, 'name_exact' FROM artists WHERE name = 'Nora Quill'",
                     (gid("the other"),))
    node.whole_pass()
    node.cur.execute("SELECT mbid::text AS mbid FROM artist_mbids am JOIN artists a ON a.id = am.artist_id WHERE a.name = 'Nora Quill'")
    assert {r["mbid"] for r in node.cur.fetchall()} == {gid("artist Nora Quill"), gid("the other")}


def test_the_act_alone_is_not_the_band_either(gulls):
    gulls.bring("Mountain Goats Gold", "A Night of Their Songs", COVERS, 2015)
    gulls.canon()
    gulls.whole_pass()
    assert gulls.albums() == {"A Night of Their Songs": ("A Night of Their Songs", None, 0)}
    assert gulls.links() == {}


@pytest.mark.parametrize("album", ("Seven Gulls", "Samplers"))
def test_a_misspelt_name_the_lengths_bear_out_is_the_band(gulls, album):
    """At the tier of a name that is only near: its album as an album's, or
    his songs on samplers one by one (the track layer)."""
    if album == "Samplers":
        for n, song in enumerate(GULLS):
            gulls.bring("Various", f"Sampler {n}", [(*song, "The Montain Goats"), ("Stone", 150 + n, "Somebody")],
                        album_artist="Various Artists")
    else:
        gulls.bring("The Montain Goats", album, off(GULLS, .4))
    gulls.canon()
    gulls.whole_pass()
    gulls.cur.execute("SELECT count(recording_mbid) AS n FROM media_files")
    assert gulls.cur.fetchone()["n"] == 8
    [(name, (mb, _tier))] = gulls.links().items()
    assert mb == GOATS


@pytest.mark.parametrize("before", ("name_fuzzy", "overlap_verified"))
def test_the_band_takes_its_mbid_from_a_name_only_near_it(gulls, before):
    """As its own files come, from a link of this release or of one before it.
    A name as far as this one is a candidate only where the dump's search
    finds nobody nearer."""
    if gulls.fake:
        pytest.skip("no candidate on a node without the dump")
    gulls.bring("Mountaingoats", "Seven Gulls", off(GULLS, .4))
    gulls.canon()
    assert gulls.links() == {"Mountaingoats": (GOATS, "name_fuzzy")}
    gulls.cur.execute("UPDATE artist_mbids SET confidence = %s", (before,))
    gulls.bring(GOATS, "Seven Gulls", GULLS, 2002)
    gulls.canon()
    assert gulls.links() == {GOATS: (GOATS, "overlap_verified")}
    assert set(gulls.holders().values()) == {(t, GOATS) for t, _s in GULLS}
    gulls.whole_pass()
    assert gulls.links() == {GOATS: (GOATS, "overlap_verified")}
    assert set(gulls.holders().values()) == {(t, GOATS) for t, _s in GULLS}


# -- two tracks of one recording ----------------------------------------------------

@pytest.mark.parametrize("order", ORDERS)
def test_the_exactly_titled_track_holds_the_recording(studio, order):
    """A best-of prints the album's recordings otherwise, and both are owned:
    each recording is the plain title's, whichever came first."""
    c, best = studio.by(BAND), "The Best of Oak Assembly"
    printed = [(f"{t} Song", sec) for t, sec in STUDIO[:6]] + [("Alder", 201), ("Birch", 212)]
    studio.mb.release(gid("release best"), best, studio.mb.release_group(gid("group best"), best, c), c,
                      [(t, sec * 1000, gid(f"Tidewater/{SONGS[n]}" if n < 6 else f"best/{t}"))
                       for n, (t, sec) in enumerate(printed)])
    studio.arrive(order, lambda: studio.bring(BAND, "Tidewater", STUDIO), lambda: studio.bring(BAND, best, printed, 2019))
    assert studio.albums() == {"Tidewater": WHOLE, best: (best, best, 8)}
    held = studio.holders()
    assert {k[0]: v[0] for k, v in held.items() if k[1] == "Tidewater"} == {t: t for t in SONGS}


def test_a_title_of_marks_alone_is_itself(node):
    """All of them fold to no word at all, and were one title."""
    record(node.mb, node.by(BAND), "Etchings", [("*", 200), ("†", 214), ("…", 190), ("+", 230)])
    node.bring(BAND, "Sketches", [("?", 205), ("!", 219), ("//", 195), ("#", 235)])
    node.bring(BAND, "Etchings", [("*", 200.4), ("†", 214.4), ("…", 190.4), ("+", 230.4)])
    node.canon()
    assert node.albums() == {"Sketches": ("Sketches", None, 0), "Etchings": ("Etchings", "Etchings", 4)}


# -- a binding no pass weighed --------------------------------------------------------

@pytest.mark.parametrize("own_album, left", ((True, 1), (False, 0)))
def test_a_song_on_anothers_album_keeps_the_binding_nobody_weighed(node, own_album, left):
    """The cascade weighs an artist's own albums. One with none is the track
    layer's, which weighs every file of his."""
    ash = node.by("Ash and Elms")
    record(node.mb, ash, "Own", STUDIO[:4])
    record(node.mb, ash, "Lost", [("Kingfisher", 400)])
    record(node.mb, node.by("Rowan Quartet"), "Elsewhere", [("Stone", 150), ("Moss", 171)])
    if own_album:
        node.bring("Ash and Elms", "Own", STUDIO[:4])
    node.bring("Rowan Quartet", "Elsewhere", [("Stone", 150), ("Moss", 171), ("Kingfisher", 257, "Ash and Elms")])
    node.cur.execute("UPDATE media_files f SET recording_mbid = %s FROM tracks t WHERE t.id = f.track_id "
                     "AND t.title = 'Kingfisher' RETURNING f.track_id", (gid("Lost/Kingfisher"),))
    node.cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version) "
                     "VALUES (%s, %s, 'overlap_verified', 3)", (gid("Lost/Kingfisher"), node.cur.fetchone()["track_id"]))
    node.canon()
    node.whole_pass()
    node.cur.execute("SELECT (SELECT count(*) FROM track_mbids WHERE recording_mbid = %(r)s) AS held, "
                     "(SELECT count(*) FROM media_files WHERE recording_mbid = %(r)s) AS stamped", {"r": gid("Lost/Kingfisher")})
    assert node.cur.fetchone() == {"held": left, "stamped": left}


# -- two records of one title -----------------------------------------------------------

BLUE = [(f"Blue {i}", 100 + 13 * i) for i in range(1, 6)]
GREEN = [(f"Green {i}", 300 + 17 * i) for i in range(1, 4)]


def _shelf(node) -> None:
    import discography
    node.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (_id(BAND), BAND))
    node.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom') "
                     "ON CONFLICT DO NOTHING", (gid(f"artist {BAND}"), _id(BAND)))
    node.cur.execute("UPDATE artists SET last_album_sync = NULL")
    discography.sync_artist_discography(_id(BAND), BAND)


def _id(name: str) -> str:
    from uuid_utils import artist_uuid
    return str(artist_uuid(name))


def _slots(node) -> tuple:
    node.cur.execute("SELECT g.gid::text AS grp, a.mb_match_confidence::text AS tier, "
                     "array_agg(t.title ORDER BY s.position) AS songs FROM albums a "
                     "JOIN mb_release_group g ON g.gid = a.musicbrainz_id "
                     "JOIN album_tracks s ON s.album_id = a.id JOIN tracks t ON t.id = s.track_id GROUP BY g.id, a.id")
    [row] = node.cur.fetchall()
    return row["grp"], row["tier"], row["songs"]


@pytest.mark.parametrize("cut", (None, "discography._persist_phantom_tracklist", "canon.content._bind"),
                         ids=("whole", "cut before the tracklist", "cut after it"))
@pytest.mark.parametrize("ripped, key", ((BLUE, "blue"), (GREEN, "green")))
def test_the_shelfs_row_becomes_the_record_of_its_title_he_rips(scratch_dsn, monkeypatch, library, ripped, key, cut):  # noqa: F811
    """His two self-titled records are one row, for an album's id is its
    title's and its artist's: the shelf gave it the first, and the rip of the
    second kept the first one's group and songs (S2 of PRECHECK-4). A node
    stopped on the way ends as the others do, one too that holds no release of
    the first (its slice gone)."""
    for conn in dump_fed(scratch_dsn, monkeypatch):
        node = Node(conn, None)
        for k, songs in (("blue", BLUE), ("green", GREEN)):
            record(node.mb, node.by(BAND), BAND, songs, key=k)
        _shelf(node)
        assert _slots(node) == (gid("group blue"), None, [t for t, _s in BLUE])
        node.cur.execute("INSERT INTO listening_history (track_id, started_at, completed) SELECT id, now(), TRUE FROM tracks "
                         "WHERE title = 'Blue 1'")
        node.bring(BAND, BAND, ripped)
        if cut:
            if key == "green":
                node.cur.execute("DELETE FROM mb_track t USING mb_medium m, mb_release r, mb_release_group g WHERE t.medium = m.id "
                                 "AND m.release = r.id AND r.release_group = g.id AND g.gid = %s", (gid("group blue"),))
            with monkeypatch.context() as m:
                m.setattr(cut, lambda *a, **k: 1 / 0)
                node.canon()
            node.cur.execute("UPDATE artists SET last_mb_sync = NULL")
        node.canon()
        want = (gid(f"group {key}"), "overlap_verified" if key == "green" else None, [t for t, _s in ripped])
        assert _slots(node) == want
        _shelf(node)
        node.whole_pass()
        assert _slots(node) == want
        assert node.albums()[BAND][2] == len(ripped)
        node.cur.execute("SELECT t.title FROM listening_history h JOIN tracks t ON t.id = h.track_id")
        assert [r["title"] for r in node.cur.fetchall()] == ["Blue 1"]


def test_the_shelfs_group_stays_where_no_recording_says_another(scratch_dsn, monkeypatch, library):  # noqa: F811
    """A rip at another speed, its songs on both records of the title: the
    pass finds none of its recordings, which is no word against the shelf's."""
    for conn in dump_fed(scratch_dsn, monkeypatch):
        node = Node(conn, None)
        songs = STUDIO[:8]
        record(node.mb, node.by(BAND), BAND, songs + [("Alder", 100), ("Birch", 110)], key="blue")
        record(node.mb, node.by(BAND), BAND, off(songs, 3), key="green")
        _shelf(node)
        [before] = {_slots(node)[0]}
        node.bring(BAND, BAND, [(t, round(sec * 1.35, 1)) for t, sec in songs])
        node.canon()
        assert _slots(node)[0] == before


# -- a row another node gave, its group with it -------------------------------------

def _picked(node, title: str, songs) -> str:
    """The row the seed gave of the band's record: its group and tracklist as their author wrote them."""
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    cur, album, artist = node.cur, str(album_uuid(title, BAND)), str(artist_uuid(BAND))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (artist, BAND))
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) VALUES (%s, %s, %s, TRUE)",
                (album, title, gid(f"group {title}")))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (album, artist))
    for n, (t, sec) in enumerate(songs, 1):
        track = str(track_uuid(t, BAND))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, t))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (track, artist))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid, length_ms, imported) "
                    "VALUES (%s, %s, 1, %s, %s, %s, TRUE)", (album, track, n, gid(f"{title}/{t}"), sec * 1000))
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (album,))
    return album


@pytest.mark.parametrize("beside", (0, 2))
def test_a_picks_row_takes_the_files_its_songs_say_and_no_others(node, beside):
    """B-704: three folders of one tag, one of them the seed's pick. The
    residue bound them by the name and the songs of that one, the deal put them on
    the pick's row, which keeps no tier's verdict, and took them off it for
    the songs of the other two: another name and another id at every pass."""
    songs = [("Movement One", 181), ("Movement Two", 192), ("Movement Three", 243), ("Movement Four", 214)]
    record(node.mb, node.by(BAND), "Tidewater", songs)
    pick = _picked(node, "Tidewater", songs)
    for k in range(1 + beside):
        node.bring(BAND, "Tidewater", songs if not k else [(f"{t} of {k}", sec + 31 * k) for t, sec in songs], folder=f"Folder {k}")

    def stands() -> list:
        node.cur.execute("""SELECT al.id::text AS id, al.title, al.mb_match_confidence::text AS tier, al.musicbrainz_id::text AS grp,
                                   (SELECT count(*) FROM album_variants av WHERE av.album_id = al.id) AS copies
                              FROM albums al ORDER BY copies, id""")
        return [tuple(r.values()) for r in node.cur.fetchall()]

    node.canon()
    first = stands()
    row = (pick, "Tidewater", None, gid("group Tidewater"))
    if beside and not node.fake:
        assert [r[1:] for r in first] == [(*row[1:], 0), ("Tidewater (Alt)", None, None, 3)] and first[0][0] == pick
    else:       # by slices a group MusicBrainz's answers do not bear out stays as it is
        assert first == [(*row, 1 + beside)]
    for _ in range(3):
        node.cur.execute("SELECT count(*) AS n FROM artists WHERE last_mb_sync IS NULL AND name = %s", (BAND,))
        assert node.cur.fetchone()["n"] == 0
        node.whole_pass()
        assert stands() == first


# -- the albums the rules of before named after another (misnamed_albums_v1) --------

LIVE = "Live at the Boiler Room"
CONCERTOS = [(f"Piano Concerto No. {n}: {m}", sec) for n, m, sec in (
    (4, "I. Allegro moderato", 1130), (4, "II. Andante con moto", 300), (4, "III. Rondo", 600),
    (5, "I. Allegro", 1210), (5, "II. Adagio", 440), (5, "III. Rondo", 620))]


def _of_before(node, tag: str, group: str, name: str = None, tier: str = "overlap_verified") -> None:
    """What the canon of before 2026-12-25 wrote of a copy: the group its
    songs' titles name, its name, and the group's recordings on the files."""
    from canon.identity import recanonicalize_album
    from database import get_db_context
    cur = node.cur
    cur.execute("SELECT al.id::text AS id FROM album_variants av JOIN albums al ON al.id = av.album_id WHERE av.raw_title = %s", (tag,))
    album = cur.fetchone()["id"]
    with get_db_context() as db:
        shown = recanonicalize_album(db, album, name or group)
        db.commit()
    cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = %s WHERE id = %s", (gid(f"group {group}"), tier, shown))
    cur.execute("""UPDATE media_files f SET recording_mbid = r.gid FROM album_variants av, tracks t, mb_recording r
                    WHERE av.id = f.album_variant_id AND av.raw_title = %s AND t.id = f.track_id AND r.name = t.title
                      AND r.id IN (SELECT mt.recording FROM mb_track mt JOIN mb_medium m ON m.id = mt.medium JOIN mb_release rl
                                     ON rl.id = m.release JOIN mb_release_group g ON g.id = rl.release_group WHERE g.gid = %s)
                """, (tag, gid(f"group {group}")))
    cur.execute("""INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version)
                   SELECT DISTINCT ON (f.recording_mbid) f.recording_mbid, f.track_id, 'overlap_verified'::mb_match_confidence, 4
                     FROM media_files f WHERE f.recording_mbid IS NOT NULL ON CONFLICT DO NOTHING""")
    cur.execute("UPDATE artists SET last_mb_sync = now()")


def _lived_with(node) -> None:
    """A rating, a listen of every song, and a session begun at a song of each album."""
    cur = node.cur
    cur.execute("UPDATE albums SET user_rating = 4 WHERE EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = albums.id)")
    cur.execute("INSERT INTO listening_history (track_id, media_file_id, started_at, completed) "
                "SELECT track_id, id, now(), TRUE FROM media_files")
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id, seed_track_id, seed_media_file_id, ended_at) "
                "SELECT DISTINCT ON (av.id) 'track', av.album_id, f.track_id, f.id, now() FROM media_files f "
                "JOIN album_variants av ON av.id = f.album_variant_id")


def _life(node) -> tuple:
    """(albums rated, {a copy's tag: its files' listens}, {the tag of a session's copy: whether the session is of its album})"""
    cur = node.cur
    cur.execute("SELECT count(user_rating) AS n FROM albums")
    rated = cur.fetchone()["n"]
    cur.execute("SELECT av.raw_title AS tag, count(*) AS n FROM listening_history h JOIN media_files f ON f.id = h.media_file_id "
                "AND f.track_id = h.track_id JOIN album_variants av ON av.id = f.album_variant_id GROUP BY 1")
    heard = {r["tag"]: r["n"] for r in cur.fetchall()}
    cur.execute("SELECT av.raw_title AS tag, s.origin_album_id = av.album_id AS his FROM listening_sessions s "
                "JOIN media_files f ON f.id = s.seed_media_file_id JOIN album_variants av ON av.id = f.album_variant_id")
    return rated, heard, {r["tag"]: r["his"] for r in cur.fetchall()}


def _step(node) -> dict:
    from canon import misnamed
    return misnamed.run()


def _under_the_concert(node) -> str:
    """A best-of on the card of the concert he owns too."""
    record(node.mb, node.by(BAND), LIVE, CONCERT)
    node.bring(BAND, LIVE, CONCERT, 2011)
    node.bring(BAND, "Greatest Hits", STUDIO, 2012)
    _of_before(node, LIVE, LIVE)
    _of_before(node, "Greatest Hits", LIVE)
    return "Greatest Hits"


def _under_the_first_album(node) -> str:
    """A best-of MusicBrainz lacks, under the singer's first record."""
    record(node.mb, node.by(BAND), BAND, CONCERT)
    node.bring(BAND, "Ultimate Oak", STUDIO)
    _of_before(node, "Ultimate Oak", BAND)
    return "Ultimate Oak"


def _under_another_volume(node) -> str:
    """A pianist's concertos, the album credited to the composer, under a disc of the same movements by another take."""
    record(node.mb, node.by("Ida Lund"), "Piano Concertos nos. 1 & 2, Vol. 2", off(CONCERTOS, 41, -33, 52, 61, 29, -47))
    record(node.mb, node.by("Ida Lund"), "Piano Concertos nos. 4 & 5", CONCERTOS)
    tag = "Joost: Piano Concertos Nos. 4 & 5, Vol. 1"
    node.bring("Ida Lund", tag, CONCERTOS, 2015, album_artist="Joost")
    _of_before(node, tag, "Piano Concertos nos. 1 & 2, Vol. 2")
    return tag


def _under_one_without_lengths(node) -> str:
    record(node.mb, node.by(BAND), "Do the Heron", [(t, None) for t in SONGS])
    node.bring(BAND, "Marsh Songs. Second Part", STUDIO)
    _of_before(node, "Marsh Songs. Second Part", "Do the Heron")
    return "Marsh Songs. Second Part"


# {the case: (what makes it, the group the canon finds for the album then)}
MISNAMED = {
    "a best-of beside the concert": (_under_the_concert, None),
    "a best-of under the first album": (_under_the_first_album, None),
    "a disc under another volume": (_under_another_volume, "Piano Concertos nos. 4 & 5"),
    "a group with no lengths": (_under_one_without_lengths, None)}


def _then(node, tag: str, group: str) -> tuple:
    """The album's title and group in the end: a node without the dump gives a group's name to the credited artist's album alone."""
    return tag if group is None or node.fake and tag.startswith("Joost") else group, group


@pytest.mark.parametrize("case", MISNAMED)
def test_an_album_named_after_another_has_its_own_title_again(node, case):
    build, group = MISNAMED[case]
    tag = build(node)
    beside = {t: a for t, a in node.albums().items() if t != tag}
    _lived_with(node)
    before = _life(node)
    assert node.albums()[tag][0] != tag
    st = _step(node)
    assert (st["albums_renamed"], st["artists_woken"]) == (1, 1)
    assert node.albums()[tag][:2] == (tag, None)
    assert _step(node)["albums_renamed"] == 0
    node.canon()
    node.whole_pass()
    assert node.albums()[tag][:2] == _then(node, tag, group)
    # the card he rated stays rated, the listens and the sessions go with the files
    assert _life(node) == before
    assert {t: a for t, a in node.albums().items() if t != tag} == beside
    cur = node.cur
    cur.execute("SELECT release_year AS y FROM albums al JOIN album_variants av ON av.album_id = al.id WHERE av.raw_title = %s", (tag,))
    year = {"_under_the_concert": 2012, "_under_another_volume": 2015}.get(build.__name__, 2004)
    assert cur.fetchone()["y"] == year
    assert _step(node)["albums_renamed"] == 0


@pytest.mark.parametrize("cut", ("canon.misnamed.leave", "canon.album_titles._sessions_follow", "canon.occurrence.settle_copies"),
                         ids=("before a copy leaves", "within the move", "at its end"))
@pytest.mark.parametrize("case", MISNAMED)
def test_a_step_cut_short_goes_on_at_the_next_start(node, case, cut):
    """Two albums to put right: the run stops at the first, then at the second."""
    build, group = MISNAMED[case]
    tag = build(node)
    record(node.mb, node.by("Seven Gulls"), "Pier", CONCERT_2)
    node.bring("Seven Gulls", "Gulls Forever", STUDIO)
    _of_before(node, "Gulls Forever", "Pier")
    _lived_with(node)
    before, listed = _life(node), node.albums()
    import importlib
    module, name = cut.rsplit(".", 1)
    real = getattr(importlib.import_module(module), name)
    for passed in (0, 1):
        with pytest.MonkeyPatch.context() as m:
            left = [passed]

            def stop(*a, **k):
                if not left[0]:
                    raise RuntimeError("the node stopped")
                left[0] -= 1
                return real(*a, **k)
            m.setattr(cut, stop)
            with pytest.raises(RuntimeError):
                _step(node)
        assert sum(node.albums()[t][0] != listed[t][0] for t in listed) == passed
        assert _life(node) == before
    assert _step(node)["albums_renamed"] == 1
    node.canon()
    node.whole_pass()
    assert node.albums()[tag][:2] == _then(node, tag, group) and node.albums()["Gulls Forever"][:2] == ("Gulls Forever", None)
    assert _life(node) == before


@pytest.mark.parametrize("by", ("user", "ai", "positional", "phantom", "a copy's places", "another node", "the seed", "no tag kept"))
def test_a_group_another_gave_is_not_the_steps_to_take(node, by):
    tag = _under_the_first_album(node)
    cur = node.cur
    if by in ("user", "ai", "positional", "phantom"):
        cur.execute("UPDATE albums SET mb_match_confidence = %s WHERE musicbrainz_id IS NOT NULL", (by,))
    elif by == "a copy's places":
        cur.execute("UPDATE album_variants SET positional_bound = TRUE")
    elif by == "another node":
        cur.execute("UPDATE albums SET imported = TRUE")
    elif by == "the seed":
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) SELECT id, 1, 9001 FROM albums WHERE musicbrainz_id IS NOT NULL")
    else:
        cur.execute("UPDATE album_variants SET raw_title = NULL")
    before = node.albums()
    st = _step(node)
    assert (st["albums_renamed"], st["artists_woken"]) == (0, 0) and node.albums() == before
    assert before[None if by == "no tag kept" else tag][0] == BAND


@pytest.mark.parametrize("tag, songs, name", (
    ("Oak Hits (CD1)", STUDIO, LIVE),                                   # a disc's number would name the album
    ("Hochwasser", off(CONCERT, 3), LIVE),                              # a retitle, the lengths of the group's
    (f"{LIVE} - Deck Art", off(CONCERT, 14), LIVE),                     # an edition by its name, no lengths asked
    ("Christmas Oak", STUDIO[:3] + [(f"Carol {n}", 150 + n) for n in range(7)], LIVE),  # not by the titles either
), ids=("a disc", "a retitle", "an edition", "too few songs"))
def test_what_the_step_leaves(node, tag, songs, name):
    record(node.mb, node.by(BAND), name, CONCERT)
    node.bring(BAND, tag, songs)
    _of_before(node, tag, name)
    before = node.albums()
    assert _step(node)["albums_renamed"] == 0
    assert node.albums() == before and before[tag][0] == name


def test_an_album_the_canon_finds_its_own_group_for_is_the_canons(node):
    tag = _under_the_first_album(node)
    record(node.mb, node.by(BAND), "Ultimate Oak", STUDIO)
    assert _step(node)["albums_renamed"] == 0 and node.albums()[tag][0] == BAND
    node.whole_pass()
    assert node.albums()[tag] == ("Ultimate Oak", "Ultimate Oak", 10)


REELS = [(f"Reel {w}", 150 + 13 * i) for i, w in enumerate("Ash Elm Oak Yew Fir Bay Fig Box Ivy Rue".split())]


def _cards(node) -> dict:
    """{a copy's folder: (its card's title, group)}"""
    node.cur.execute("""SELECT av.directory_path AS d, al.title, g.name AS grp FROM album_variants av
                          JOIN albums al ON al.id = av.album_id LEFT JOIN mb_release_group g ON g.gid = al.musicbrainz_id""")
    return {r["d"].split(f"/{BAND}/")[1]: (r["title"], r["grp"]) for r in node.cur.fetchall()}


def _card_of(title: str, credit: str = BAND) -> str:
    from uuid_utils import album_uuid
    return str(album_uuid(title, credit))


def _another_record(node, title: str, how: str) -> None:
    """Another record of the band's by that title: ten other songs, listed, sent by another node or his."""
    group = record(node.mb, node.by(BAND), title, REELS)
    if how == "his":
        node.bring(BAND, title, REELS, 1999, folder="the real one")
        node.cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' WHERE id = %s",
                         (group, _card_of(title)))
        return
    node.cur.execute("INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence, imported) VALUES (%s, %s, %s, %s, %s)",
                     (_card_of(title), title, group, "phantom" if how == "listed" else "overlap_verified", how != "listed"))
    node.cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT %s, id, 'primary' FROM artists WHERE name = %s",
                     (_card_of(title), BAND))


@pytest.mark.parametrize("how", ("listed", "another node's", "his"))
@pytest.mark.parametrize("build", (_under_the_concert, _under_the_first_album), ids=("the group's copy beside", "alone"))
def test_a_card_that_stands_is_not_joined(node, build, how, caplog):
    """A record of the same name is another record: the album would have its group, its cover and its places."""
    tag = build(node)
    _another_record(node, tag, how)
    _lived_with(node)
    before, life = _cards(node), _life(node)
    assert before[tag][0] != tag
    with caplog.at_level("INFO"):
        st = _step(node)
    assert (st["albums_renamed"], st["artists_woken"]) == (0, 0) and (_cards(node), _life(node)) == (before, life)
    said = [r.getMessage() for r in caplog.records if r.name == "canon.album_titles"]
    assert len(said) == 1 and said[0].startswith(f"{BAND}: '{tag}' stays in the album ")
    if how != "his":
        node.cur.execute("DELETE FROM albums WHERE id = %s", (_card_of(tag),))
        assert _step(node)["albums_renamed"] == 1 and _cards(node)[tag][0] == tag


def test_a_disc_does_not_follow_another_onto_a_card_of_a_third_name(node):
    """The folder rule puts a disc with its sibling, which stands on another record's card."""
    record(node.mb, node.by(BAND), LIVE, CONCERT)
    node.bring(BAND, "Greatest Hits", STUDIO, folder="Hits/CD1")
    _of_before(node, "Greatest Hits", LIVE)
    record(node.mb, node.by(BAND), "Low Water", REELS)
    node.bring(BAND, "Low Water", REELS, folder="Hits/CD2")
    node.cur.execute("UPDATE album_variants SET raw_title = 'Greatest Hits'")
    before = _cards(node)
    assert before["Hits/CD1"][0] == LIVE and before["Hits/CD2"][0] == "Low Water"
    assert _step(node)["albums_renamed"] == 0 and _cards(node) == before


def test_an_album_goes_whole_only_where_each_copy_has_a_card_to_go_to(node):
    """The row is by its id the best-of's, so the concert's own copy would leave it too: for a card that is another's."""
    record(node.mb, node.by(BAND), LIVE, CONCERT)
    node.bring(BAND, LIVE, CONCERT, 2011)
    _of_before(node, LIVE, LIVE)
    node.bring(BAND, "Ultimate Oak", STUDIO)
    _of_before(node, "Ultimate Oak", LIVE)
    node.cur.execute("UPDATE albums SET id = %s, title = 'Ultimate Oak' WHERE id = %s", (_card_of("Ultimate Oak"), _card_of(LIVE)))
    node.cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (_card_of(LIVE), LIVE))
    before = _cards(node)
    assert _step(node)["albums_renamed"] == 0 and _cards(node) == before
    node.cur.execute("DELETE FROM albums WHERE id = %s", (_card_of(LIVE),))
    assert _step(node)["albums_renamed"] == 1
    assert {f: c[0] for f, c in _cards(node).items()} == {LIVE: LIVE, "Ultimate Oak": "Ultimate Oak"}


def _in_starts(node, cut: bool) -> int:
    """The step to its end, or stopped after each group's albums that leave and begun again. Returns how many left."""
    from canon import misnamed
    if not cut:
        return _step(node)["albums_renamed"]
    real, left = misnamed.leave, []

    def once(leaving, *a):
        real(leaving, *a)
        left.extend(leaving)
        raise RuntimeError("the node stopped")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(misnamed, "leave", once)
        for _ in range(5):
            try:
                _step(node)
                return len(left)
            except RuntimeError:
                pass
    raise AssertionError("the step does not end")


@pytest.mark.parametrize("cut", (False, True), ids=("whole", "cut after each"))
def test_of_two_that_would_have_one_title_the_first_has_it(node, cut):
    """Two best-ofs of one name, each under a concert: two records till now, and not one of two copies by the step."""
    for concert, songs, folder in ((LIVE, CONCERT, "Hits 2012"), ("Under a Red Sky", CONCERT_2, "Hits 2015")):
        record(node.mb, node.by(BAND), concert, songs)
        node.bring(BAND, folder, STUDIO)
        _of_before(node, folder, concert)
    node.cur.execute("UPDATE album_variants SET raw_title = 'Greatest Hits'")
    before = _cards(node)
    first, second = sorted(before, key=lambda f: gid(f"group {before[f][1]}"))
    assert _in_starts(node, cut) == 1
    then = {first: ("Greatest Hits", None), second: before[second]}
    assert _cards(node) == then and _step(node)["albums_renamed"] == 0
    node.canon()
    node.whole_pass()
    assert _cards(node) == then


@pytest.mark.parametrize("cut", (False, True), ids=("whole", "cut after each"))
def test_two_copies_of_one_album_leave_it_as_one(node, cut):
    record(node.mb, node.by(BAND), LIVE, CONCERT)
    node.bring(BAND, "Greatest Hits", STUDIO)
    node.bring(BAND, "Greatest Hits", off(STUDIO, .4), folder="Greatest Hits [LP]")
    _of_before(node, "Greatest Hits", LIVE)
    assert {c[0] for c in _cards(node).values()} == {LIVE}
    assert _in_starts(node, cut) == 1
    assert _cards(node) == dict.fromkeys(("Greatest Hits", "Greatest Hits [LP]"), ("Greatest Hits", None))


@pytest.mark.parametrize("cut", (False, True), ids=("whole", "cut after each"))
def test_a_title_another_album_gives_up_in_the_run_is_free(node, cut):
    """One by its id "Greatest Hits" is not that record either; the other is asked first, and both have their own titles."""
    concert = next(t for t in (LIVE, "Under a Red Sky", "Low Water", "Rope", "Quay")
                   if gid(f"group {t}") < gid("group Greatest Hits"))
    record(node.mb, node.by(BAND), concert, off(REELS, 31))
    node.bring(BAND, "Greatest Hits", REELS)
    _of_before(node, "Greatest Hits", concert)
    record(node.mb, node.by(BAND), "Greatest Hits", CONCERT)
    node.bring(BAND, "Ultimate Oak", STUDIO)
    _of_before(node, "Ultimate Oak", "Greatest Hits")
    assert _cards(node) == {"Greatest Hits": (concert,) * 2, "Ultimate Oak": ("Greatest Hits",) * 2}
    assert _in_starts(node, cut) == 2
    assert _cards(node) == {t: (t, None) for t in ("Greatest Hits", "Ultimate Oak")}


TWO_CARDS = {   # {case: (the second folder's credit, on the concert's card or each on the other's, whose id is less)}
    "two spellings": ("The Oak Assembly", "the concert's", True), "two spellings, the other order": ("The Oak Assembly", "the concert's", False),
    "one spelling": (BAND, "the concert's", True), "one spelling, the other order": (BAND, "the concert's", False),
    "each on the other's": ("The Oak Assembly", "the other's", True)}


def _on_two_cards(node, credit: str, where: str, less: bool) -> dict:
    """One best-of in two folders, on two cards, both wrongly of the concert's group: the first folder's is the
    concert's by its id, or the second folder's; the second's is by its id the first's. Returns what a scan would make."""
    concert = next(t for t in (LIVE, "Under a Red Sky", "Low Water", "Rope", "Quay", "Fen")
                   if (_card_of(t) < _card_of("Greatest Hits")) is less)
    group = record(node.mb, node.by(BAND), concert, CONCERT)
    node.bring(BAND, "Greatest Hits", STUDIO, folder="Hits 2012")
    _of_before(node, "Greatest Hits", concert)
    node.bring(BAND, "Greatest Hits", off(STUDIO, .4), album_artist=credit, folder="Hits 2015")
    cur = node.cur
    cur.execute("UPDATE albums SET id = %s, musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' WHERE id = %s",
                (_card_of("Greatest Hits"), group, _card_of("Greatest Hits", credit)))
    if where == "the other's":
        cur.execute("UPDATE albums SET id = %s, title = 'Greatest Hits' WHERE id = %s",
                    (_card_of("Greatest Hits", credit), _card_of(concert)))
    assert len({c[0] for c in _ids(node).values()}) == 2 and {c[1] for c in _cards(node).values()} == {concert}
    return {"Hits 2012": (_card_of("Greatest Hits"), "Greatest Hits"), "Hits 2015": (_card_of("Greatest Hits", credit), "Greatest Hits")}


def _ids(node) -> dict:
    """{a copy's folder: (its card's id, title)}"""
    node.cur.execute("SELECT av.directory_path AS d, al.id::text AS id, al.title FROM album_variants av JOIN albums al ON al.id = av.album_id")
    return {r["d"].rsplit("/", 1)[1]: (r["id"], r["title"]) for r in node.cur.fetchall()}


@pytest.mark.parametrize("cut", (None, "canon.misnamed.leave", "canon.album_titles._ungroup", "canon.album_titles._move",
                                 "canon.occurrence.settle_copies"),
                         ids=("whole", "before they leave", "at the groups", "between the groups and the moves", "at its end"))
@pytest.mark.parametrize("case", TWO_CARDS)
def test_a_card_the_step_empties_is_free(node, case, cut):
    """The first goes to the card the second leaves, or is on by right of its tag: both have their own title again, on
    the cards a scan of the two folders would make."""
    then = _on_two_cards(node, *TWO_CARDS[case])
    _lived_with(node)
    before, life = _ids(node), _life(node)
    if cut:
        from canon import misnamed
        real = misnamed.leave

        def stop(*_a, **_k):
            raise RuntimeError("the node stopped")

        def leave(*a):
            m.setattr(cut, stop)                # not before: who leaves is asked by the same moves, tried and taken back
            misnamed.leave(*a) if misnamed.leave is stop else real(*a)
        with pytest.MonkeyPatch.context() as m:
            m.setattr(misnamed, "leave", leave)
            with pytest.raises(RuntimeError):
                _step(node)
        assert _ids(node) == before
    assert _step(node)["albums_renamed"] == 2
    assert _ids(node) == then and {c[1] for c in _cards(node).values()} == {None}
    assert _life(node)[1:] == life[1:] and _step(node)["albums_renamed"] == 0
    node.canon()
    node.whole_pass()
    assert {c[1] for c in _ids(node).values()} == {"Greatest Hits"} and {c[1] for c in _cards(node).values()} == {None}


def test_a_card_whose_own_copy_cannot_leave_is_not_free(node):
    _on_two_cards(node, *TWO_CARDS["two spellings"])
    node.cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Greatest Hits')", (_card_of("Greatest Hits", "The Oak Assembly"),))
    before = _ids(node)
    assert _step(node)["albums_renamed"] == 0 and _ids(node) == before


def test_a_bootleg_of_the_group_is_the_group(node):
    """MusicBrainz files a bootleg of other takes, under another name, in the album's own group."""
    tag = _under_the_first_album(node)
    node.cur.execute("SELECT id FROM mb_release_group WHERE gid = %s", (gid(f"group {BAND}"),))
    node.mb.release(gid("release boot"), BAND, node.cur.fetchone()["id"], node.by(BAND),
                    [(t, sec * 1000, gid(f"boot/{t}")) for t, sec in STUDIO], status=3)
    before = node.albums()
    assert _step(node)["albums_renamed"] == 0 and node.albums() == before and before[tag][0] == BAND


@pytest.mark.parametrize("without", ("the group", "its tracklists"))
def test_a_node_that_holds_no_rows_of_the_group_leaves_the_album(node, without):
    tag = _under_the_first_album(node)
    cur = node.cur
    if without == "the group":
        cur.execute("UPDATE mb_release_group SET gid = gen_random_uuid() WHERE gid = %s", (gid(f"group {BAND}"),))
    else:
        cur.execute("DELETE FROM mb_track")
    before = node.albums()[tag][0]
    assert _step(node)["albums_renamed"] == 0 and node.albums()[tag][0] == before == BAND


def test_a_start_runs_the_step_once(node, scratch_dsn, monkeypatch, caplog):
    from urllib.parse import urlparse
    import db_migrate
    import seed_import
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(host=url.hostname, port=url.port, user=url.username, password=url.password,
                           db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, f"postgres_{key}", value)
    marked = db_migrate._marked
    monkeypatch.setattr(db_migrate, "_marked", lambda c, name: marked(c, name) if name == "misnamed_albums_v1" else True)
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    tag = _under_the_first_album(node)
    node.cur.execute("DELETE FROM _schema_migrations WHERE filename = 'misnamed_albums_v1'")
    with caplog.at_level("INFO"):
        first = db_migrate.apply_pending()
    assert first["misnamed_albums"]["albums_renamed"] == 1 and node.albums()[tag][:2] == (tag, None)
    assert [r.getMessage() for r in caplog.records if r.name == "canon.misnamed"] == [
        f"misnamed_albums_v1: {BAND}: '{tag}' has its own title again, not '{BAND}': its songs are not that record's "
        "by their lengths or takes"]
    _of_before(node, tag, BAND)
    assert "misnamed_albums" not in db_migrate.apply_pending() and node.albums()[tag][0] == BAND
