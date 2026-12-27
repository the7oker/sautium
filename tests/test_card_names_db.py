"""Which copies are one card, and what each is called, on the rows of a node
(CARD-NAME-1; the rule itself: test_card_names.py).

What the owner gave a card — a rating, a cover, an evening, a listen, a
description, a slot of the queue — goes with the songs it was given for: when
two cards trade names, when discs that lay on two cards come to one, when a
card parts. On a node with the dump, where the one-time step (card_names_v1)
does it, and on one fed by slices, where the step wakes the artists and the
canon does it by MusicBrainz's answers.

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

from mb_fakes import drain, gid  # noqa: E402
from tests.test_canon_takes_db import BAND, STUDIO, node  # noqa: E402,F401
from tests.test_copy_removal_db import library  # noqa: E402,F401
from uuid_utils import album_uuid  # noqa: E402

NIGHT = [(f"Lantern {i}", 150 + 17 * i) for i in range(1, 9)]
DAWN = [(f"Rooster {i}", 141 + 19 * i) for i in range(1, 8)]
DEMOS = [(f"Sketch {i}", 97 + 23 * i) for i in range(1, 7)]


class Shelf:
    """The band's cards, as a canon before this rule left them."""

    def __init__(self, node, band=BAND):
        self.node, self.cur, self.band = node, node.cur, band
        self.n = 0

    def group(self, title, *releases, comment=None, kind="Album") -> str:
        """MusicBrainz's group of these releases: (title, disc, disc, …); a
        song on a second disc of one is another take."""
        mb, credit = self.node.mb, self.node.by(self.band)
        group = gid(f"group {self.band} {title} {comment}")
        row = mb.release_group(group, title, credit, kind)
        self.cur.execute("UPDATE mb_release_group SET comment = %s WHERE id = %s", (comment, row))
        for name, *discs in releases:
            release, had = None, set()
            for n, songs in enumerate(discs, 1):
                listed = [(t, sec * 1000, gid(f"{group}/{name}/{t}" + (f"/{n}" if t in had else ""))) for t, sec in songs]
                had |= {t for t, _sec in songs}
                if release is None:
                    release = mb.release(gid(f"release {group} {name}"), name, row, credit, listed)
                else:
                    mb.disc(release, n, None, credit, listed)
        return group

    def copy(self, tag, songs, title=None, group=None, tier="overlap_verified") -> None:
        """A folder of files, its card called `title` until the step."""
        self.node.bring(self.band, tag, songs)
        if title or group:
            self.card(tag, title or tag, group, tier)

    def card(self, tag, title, group=None, tier="overlap_verified") -> None:
        self.cur.execute("UPDATE albums SET id = %s, title = %s, musicbrainz_id = %s, mb_match_confidence = %s WHERE id = %s",
                         (str(album_uuid(title, self.band)), title, group, tier if group else None, self.album(tag)))

    def album(self, tag) -> str:
        self.cur.execute("SELECT DISTINCT v.album_id::text AS id FROM album_variants v JOIN media_files f "
                         "ON f.album_variant_id = v.id WHERE f.raw_album = %s AND f.raw_artist = %s", (tag, self.band))
        (row,) = self.cur.fetchall()
        return row["id"]

    def step(self) -> None:
        """What a node's start does once, and the canon that follows it."""
        import db_migrate
        self.stats = db_migrate._name_cards()
        if self.node.fake:
            self.node.canon()

    def names(self) -> dict:
        """{the tag of a file: (its card's title, its group's name)}"""
        self.cur.execute("""
            SELECT DISTINCT f.raw_album AS tag, al.title, g.name AS grp FROM media_files f
              JOIN album_variants v ON v.id = f.album_variant_id JOIN albums al ON al.id = v.album_id
              LEFT JOIN mb_release_group g ON g.gid = al.musicbrainz_id WHERE f.raw_artist = %s""", (self.band,))
        rows = self.cur.fetchall()
        assert len({r["tag"] for r in rows}) == len(rows), rows
        return {r["tag"]: (r["title"], r["grp"]) for r in rows}

    def titles(self) -> dict:
        return {tag: title for tag, (title, _g) in self.names().items()}

    def live(self, tag) -> int:
        """A life of its own for the card of a tag: everything that names an album, once."""
        self.n += 1
        n, album, cur = self.n, self.album(tag), self.cur
        cur.execute("UPDATE albums SET user_rating = %s, cover_url = %s WHERE id = %s",
                    (n if n <= 5 else n - 4.5, f"cover {n}", album))
        cur.execute("INSERT INTO album_descriptions (album_id, source, summary) VALUES (%s, 'lastfm', %s)",
                    (album, f"about {n}"))
        cur.execute("INSERT INTO ai_album_refusals (album_id, mbid) VALUES (%s, %s)", (album, str(n) * 32))
        cur.execute("""WITH s AS (INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at)
                                  VALUES ('album', %s, %s, now()) RETURNING id)
                       INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id)
                       SELECT s.id, row_number() OVER (ORDER BY f.id), f.track_id, f.id, v.album_id
                         FROM s, media_files f JOIN album_variants v ON v.id = f.album_variant_id
                        WHERE v.album_id = %s""", (f"evening {n}", album, album))
        cur.execute("""INSERT INTO listening_history (media_file_id, track_id, started_at, completed)
                       SELECT f.id, f.track_id, now(), true FROM media_files f WHERE f.raw_album = %s""", (tag,))
        return n

    def life(self, tag) -> dict:
        """What the card of a tag's files has now."""
        album = self.album(tag)
        self.cur.execute("""
            SELECT al.user_rating::float AS rating, al.cover_url AS cover,
                   (SELECT array_agg(summary ORDER BY summary) FROM album_descriptions WHERE album_id = al.id) AS about,
                   (SELECT array_agg(left(mbid::text, 1) ORDER BY mbid) FROM ai_album_refusals WHERE album_id = al.id) AS refused,
                   (SELECT array_agg(title ORDER BY title) FROM listening_sessions WHERE origin_album_id = al.id) AS evenings
              FROM albums al WHERE al.id = %s""", (album,))
        return self.cur.fetchone()

    def astray(self) -> list:
        """What names one album while the file it means lies on another: a slot
        of an evening, a listen whose track is not its file's."""
        self.cur.execute("""
            SELECT 'slot' AS what, f.raw_album FROM session_tracks st JOIN media_files f ON f.id = st.media_file_id
              JOIN album_variants v ON v.id = f.album_variant_id
             WHERE st.album_id IS DISTINCT FROM v.album_id OR st.track_id <> f.track_id
            UNION ALL
            SELECT 'listen', f.raw_album FROM listening_history h JOIN media_files f ON f.id = h.media_file_id
             WHERE h.track_id <> f.track_id
            UNION ALL
            SELECT 'genre or artist', al.title FROM albums al
             WHERE EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)
               AND NOT EXISTS (SELECT 1 FROM album_artists aa WHERE aa.album_id = al.id)""")
        return self.cur.fetchall()

    def rows(self) -> list:
        """Everything the step writes, to be compared."""
        self.cur.execute("""
            SELECT v.id AS copy, v.edition, v.release_mbid, al.id::text AS album, al.title, al.title_latin, al.musicbrainz_id,
                   al.mb_match_confidence, al.release_year, f.id AS file, f.disc, f.track_id, f.recording_mbid
              FROM media_files f JOIN album_variants v ON v.id = f.album_variant_id JOIN albums al ON al.id = v.album_id
             WHERE f.raw_artist = %s ORDER BY f.id""", (self.band,))
        return [dict(r) for r in self.cur.fetchall()]

    def placed(self) -> list:
        """Which card each file is on, and its disc of it."""
        return [(r["file"], r["copy"], r["album"], r["title"], r["musicbrainz_id"], r["disc"]) for r in self.rows()]

    def page(self, tag) -> list:
        """The page of a tag's card, (disc, number, title, seconds), which is
        what plays and what an evening of it keeps."""
        from entity_hydration import hydrate_albums
        from playback import sessions
        from routers import albums, player
        album = self.album(tag)
        shown = albums.get_album(album, variant_id=None)["tracks"]
        ids = [t["media_file_id"] for t in shown]
        assert [r["id"] for r in player._album_rows(album)] == ids
        played = {"id": 0, "origin": "album", "title": "", "origin_album_id": album, "seed_track_id": None}
        assert [mid for _t, mid, _a in sessions._snapshot_slots_for(self.cur, played, [])] == ids
        assert hydrate_albums([album])[0]["track_count"] == len(ids)
        return [(t["disc_number"], t["track_number"], t["title"], int(t["duration"])) for t in shown]

    def settled(self) -> bool:
        """No tier gave what the deal took back: the artist would be asked at every pass."""
        self.cur.execute("SELECT 1 FROM artists WHERE name = %s AND last_mb_sync IS NULL", (self.band,))
        return self.cur.fetchone() is None

    def stays(self) -> None:
        """A whole pass keeps the names, a second step and pass every row."""
        placed = self.placed()
        self.node.whole_pass()
        assert self.placed() == placed
        was = self.rows()
        self.step()
        self.node.whole_pass()
        assert self.rows() == was


@pytest.fixture
def shelf(node):  # noqa: F811
    return Shelf(node)


@pytest.fixture
def editions(shelf):
    """A group of two editions that share no song."""
    shelf.tide = shelf.group("Tidewater", ("Tidewater", STUDIO), ("Tidewater (Night Sessions)", NIGHT))
    return shelf


# -- what the owner gave a card goes with its songs --------------------------------

@pytest.mark.parametrize("were", [("Tidewater (Alt)", "Tidewater"), ("Tidewater (Night Sessions)", "Tidewater"),
                                  ("Tidewater", "Tidewater (Alt)"), ("Tidewater", "Tidewater (Night Sessions)")],
                         ids=("a chain", "a trade", "one is right", "both are"))
def test_the_plain_title_is_its_editions(editions, were):
    s = editions
    s.copy("Tidewater", STUDIO)
    s.copy("Tidewater (Night Sessions)", NIGHT)
    for tag, title in (("Tidewater", "aside"), ("Tidewater (Night Sessions)", were[1]), ("Tidewater", were[0])):
        s.card(tag, title, s.tide)
    lives = {tag: s.live(tag) for tag in ("Tidewater", "Tidewater (Night Sessions)")}
    s.step()
    assert s.names() == {t: (t, "Tidewater") for t in lives}
    for tag, n in lives.items():
        assert s.life(tag) == {"rating": n, "cover": f"cover {n}", "about": [f"about {n}"], "refused": [str(n)],
                               "evenings": [f"evening {n}"]}
        assert s.album(tag) == str(album_uuid(tag, BAND))
    assert s.astray() == []
    s.stays()


@pytest.mark.parametrize("one_folder", [False, True], ids=("a folder each", "one folder"))
def test_two_discs_under_two_names_are_one_card(shelf, one_folder):
    """Both tagged disc 1. The page and the player take them in the discs'
    order, each called by its tag; what either card had is the one's."""
    s = shelf
    box = s.group("Lighthouse", ("Lighthouse", NIGHT, DAWN))
    if one_folder:
        import scanner
        from config import settings
        root = f"{settings.music_library_path}/{BAND}/Lighthouse"
        scanner.import_metadata([(root, {
            "file_path": f"{root}/{tag[-6:-1]}{n}.flac", "title": t, "artist": BAND, "album_artist": BAND, "album": tag,
            "year": 2004, "date": "2004", "track_number": n, "disc_number": 1, "track_total": None, "disc_total": None,
            "duration_seconds": sec, "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16,
            "barcode": None}) for tag, songs in (("Lighthouse (Sunset)", NIGHT), ("Lighthouse (Sunrise)", DAWN))
            for n, (t, sec) in enumerate(songs, 1)], sink=scanner.LOCAL_FILES, stats={})
        s.card("Lighthouse (Sunrise)", "Lighthouse (Alt)", box)
        s.card("Lighthouse (Sunset)", "Lighthouse", box)
    else:
        s.copy("Lighthouse (Sunrise)", DAWN, "Lighthouse (Alt)", box)
        s.copy("Lighthouse (Sunset)", NIGHT, "Lighthouse", box)
    more, less = s.live("Lighthouse (Sunset)"), s.live("Lighthouse (Sunrise)")
    from playback.queue import items_for_media_ids, rebind_origins
    s.cur.execute("SELECT id FROM media_files WHERE raw_album = 'Lighthouse (Sunrise)' ORDER BY track_number LIMIT 1")
    (slot,) = items_for_media_ids([s.cur.fetchone()["id"]])

    s.step()
    assert set(s.names().values()) == {("Lighthouse", "Lighthouse")}
    album = s.album("Lighthouse (Sunset)")
    assert album == s.album("Lighthouse (Sunrise)") == str(album_uuid("Lighthouse", BAND))
    assert s.life("Lighthouse (Sunset)") == {
        "rating": more, "cover": f"cover {more}", "about": [f"about {more}"], "refused": [str(more), str(less)],
        "evenings": [f"evening {more}", f"evening {less}"]}
    assert s.astray() == [] and rebind_origins([slot]) == [None]

    from routers import albums, player
    page = albums.get_album(album, variant_id=None)
    order = [t for t, _s in NIGHT + DAWN]
    assert [t["title"] for t in page["tracks"]] == order == [r["title"] for r in player._album_rows(album)]
    assert [t["disc_number"] for t in page["tracks"]] == [1] * len(NIGHT) + [2] * len(DAWN)
    assert page["disc_names"] == {1: "Sunset", 2: "Sunrise"}
    from playback import sessions
    played = {"id": 0, "origin": "album", "title": "", "origin_album_id": album, "seed_track_id": None}
    slots = sessions._snapshot_slots_for(s.cur, played, [])
    s.cur.execute("SELECT title FROM tracks t JOIN unnest(%s::uuid[]) WITH ORDINALITY o(id, n) ON o.id = t.id ORDER BY o.n",
                  ([x[0] for x in slots],))
    assert [r["title"] for r in s.cur.fetchall()] == order
    s.stays()


def test_an_evening_goes_with_a_song_that_is_the_second_of_its_title_now(shelf):
    """The discs' folders lie side by side: one card makes them one copy, and
    a title both have is told apart (tracks.occurrence)."""
    s = shelf
    box = s.group("Lighthouse", ("Lighthouse", NIGHT, DAWN + NIGHT[:1]))
    for tag, songs in (("Lighthouse", NIGHT), ("Lighthouse (Sunrise)", DAWN + [(NIGHT[0][0], 300)])):
        s.node.bring(s.band, tag, songs, folder=f"Lighthouse/CD{1 + (songs is not NIGHT)}")
        s.card(tag, tag, box)
        s.live(tag)
    s.cur.execute("""INSERT INTO listening_sessions (origin, title, origin_album_id, seed_track_id, seed_media_file_id, ended_at)
                     SELECT 'track', 'from it on', v.album_id, f.track_id, f.id, now()
                       FROM media_files f JOIN album_variants v ON v.id = f.album_variant_id WHERE f.duration_seconds = 300""")
    s.step()
    assert s.album("Lighthouse") == s.album("Lighthouse (Sunrise)")
    s.cur.execute("""SELECT s.seed_track_id = f.track_id AND s.origin_album_id = v.album_id AS follows
                       FROM listening_sessions s JOIN media_files f ON f.id = s.seed_media_file_id
                       JOIN album_variants v ON v.id = f.album_variant_id""")
    assert [r["follows"] for r in s.cur.fetchall()] == [True]
    s.cur.execute("SELECT count(DISTINCT track_id) AS n FROM media_files WHERE raw_artist = %s", (s.band,))
    assert s.cur.fetchone()["n"] == len(NIGHT) + len(DAWN) + 1
    assert s.astray() == []
    s.stays()


def test_two_discs_of_the_same_songs_are_listed_whole(shelf):
    """An album and a concert of it, a disc each of one set: their songs have
    the same titles, so each is one track in two takes."""
    s = shelf
    live = [(t, sec + 40) for t, sec in STUDIO[:4]] + NIGHT[:5]
    box = s.group("Lighthouse", ("Lighthouse", STUDIO, live))
    s.copy("Lighthouse", STUDIO, "Lighthouse", box)
    s.copy("Live from the Quay", live, "Lighthouse (Live from the Quay)", box)
    album, concert = s.page("Lighthouse"), s.page("Live from the Quay")
    s.step()
    assert s.album("Lighthouse") == s.album("Live from the Quay")
    assert s.page("Lighthouse") == album + [(2, n, title, sec) for _d, n, title, sec in concert]
    s.stays()


def test_a_second_rip_of_a_disc_lists_no_song_twice(shelf):
    """One of them in a box's folder, "CD 04": no disc of the album's own."""
    s = shelf
    group = s.group("Lighthouse", ("Lighthouse", NIGHT))
    s.node.bring(BAND, "Lighthouse", NIGHT[:7], folder="The Works/CD 04 - Lighthouse")
    s.node.bring(BAND, "Lighthouse", NIGHT, folder="Lighthouse")
    s.card("Lighthouse", "Lighthouse", group)
    s.step()
    assert s.page("Lighthouse") == [(1, n, title, sec) for n, (title, sec) in enumerate(NIGHT, 1)]
    s.stays()


def test_what_the_step_may_not_break(shelf):
    """A shelf of every kind of change at once: every file has a card, and its
    page the file's song, but for a second rip's; a row known elsewhere keeps
    its id; what the owner gave is there, on the songs it was given for; and
    the next passes change nothing."""
    s = shelf
    live = [(t, sec + 40) for t, sec in DAWN[:4]] + DEMOS[:3]
    tide = s.group("Tidewater", ("Tidewater", STUDIO), ("Tidewater (Night Sessions)", STUDIO, NIGHT))
    light = s.group("Lighthouse", ("Lighthouse", DAWN, live))
    s.group("Night Boat", ("Night Boat", NIGHT))
    s.copy("Tidewater", STUDIO, "Tidewater (Alt)", tide)
    s.copy("Tidewater (Night Sessions) (CD1)", STUDIO, "Tidewater", tide)
    s.copy("Tidewater (Night Sessions) (CD2)", NIGHT, "Tidewater (Alt 2)", tide)
    s.copy("Tidewater - Night Boat", NIGHT, "Tidewater (Night Boat)", tide)
    s.copy("Kitchen Tapes", DEMOS, "Tidewater (Alt 3)", tide, tier=None)
    s.copy("Lighthouse", DAWN, "Lighthouse", light)
    s.copy("Live from the Quay", live, "Lighthouse (Live from the Quay)", light)
    s.copy("Lighthouse [Vinyl]", DAWN, "Lighthouse (Alt)", light)
    tags = sorted(s.titles())
    lives = {tag: s.live(tag) for tag in tags}
    rated = {tag: s.life(tag)["rating"] for tag in tags}
    s.cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (s.album("Lighthouse"),))

    def kept():
        s.cur.execute("""
            SELECT (SELECT count(*) FROM listening_sessions) AS sessions, (SELECT count(*) FROM listening_history) AS listens,
                   (SELECT count(*) FROM session_tracks WHERE media_file_id IS NOT NULL AND album_id IS NOT NULL) AS slots,
                   (SELECT array_agg(album_id::text) FROM seed_picks) AS known,
                   (SELECT count(*) FROM media_files f LEFT JOIN album_variants v ON v.id = f.album_variant_id
                     WHERE v.album_id IS NULL) AS homeless,
                   (SELECT count(*) FROM albums al WHERE user_rating IS NOT NULL
                       AND NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)) AS rated_nothing""")
        return dict(s.cur.fetchone())

    def shown():
        """{a tag: the songs of its files its card's page has}"""
        s.cur.execute("""SELECT f.raw_album AS tag, t.title, f.duration_seconds::int AS sec
                           FROM media_files f JOIN tracks t ON t.id = f.track_id""")
        files = s.cur.fetchall()
        pages = {tag: {(title, sec) for _d, _n, title, sec in s.page(tag)} for tag in tags}
        return {tag: {(f["title"], f["sec"]) for f in files if f["tag"] == tag} & pages[tag] for tag in tags}
    were, had = shown(), kept()
    s.step()
    assert shown() == were and kept() == had | {"rated_nothing": 0} and s.astray() == []
    cards = {tag: s.album(tag) for tag in tags}
    assert len(set(cards.values())) < len(tags)
    for album in set(cards.values()):
        on = [tag for tag in tags if cards[tag] == album]
        assert s.life(on[0])["rating"] in {rated[tag] for tag in on}
        assert {e for tag in on for e in s.life(tag)["evenings"]} == {f"evening {lives[tag]}" for tag in on}
    s.stays()
    assert shown() == were and kept() == had | {"rated_nothing": 0}


def test_a_card_of_two_records_parts(editions):
    """Its life stays with most of its songs; an evening's slots go with the files."""
    s = editions
    s.copy("Tidewater", STUDIO)
    s.copy("Tidewater (Night Sessions)", NIGHT)
    s.card("Tidewater", "Tidewater", s.tide)
    s.cur.execute("UPDATE album_variants SET album_id = %s", (s.album("Tidewater"),))
    s.cur.execute("DELETE FROM albums a WHERE NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = a.id)")
    n = s.live("Tidewater")
    s.step()
    assert s.titles() == {t: t for t in ("Tidewater", "Tidewater (Night Sessions)")}
    assert s.life("Tidewater")["rating"] == n and s.life("Tidewater")["evenings"] == [f"evening {n}"]
    assert s.life("Tidewater (Night Sessions)") == {"rating": None, "cover": None, "about": None, "refused": None,
                                                    "evenings": None}
    assert s.astray() == []
    s.stays()


def test_a_card_of_another_record_leaves_the_group_and_is_called_by_its_tag(editions):
    s = editions
    s.copy("Tidewater", STUDIO, "Tidewater", s.tide)
    s.copy("Kitchen Sketches", DEMOS, "Tidewater (Alt)", s.tide, tier=None)
    n = s.live("Kitchen Sketches")
    s.step()
    assert s.names() == {"Tidewater": ("Tidewater", "Tidewater"), "Kitchen Sketches": ("Kitchen Sketches", None)}
    assert s.life("Kitchen Sketches")["rating"] == n and s.life("Kitchen Sketches")["evenings"] == [f"evening {n}"]
    s.cur.execute("SELECT mb_match_confidence AS tier FROM albums WHERE title = 'Kitchen Sketches'")
    assert s.cur.fetchone()["tier"] is None
    s.stays()


@pytest.mark.parametrize("tag", ["Tidewater (Bonus Tracks)", "Tidewater - Symphonic Version (Single Edit)"])
@pytest.mark.parametrize("beside", [False, True])
def test_songs_musicbrainz_does_not_list_stay_where_their_tag_says(shelf, tag, beside):
    """The canon gives such a copy its neighbour's group, so the deal takes it
    from none: a pass would bring back what the step took out. A copy alone
    MusicBrainz's answers are no witness of, and it leaves for good."""
    group = shelf.group("Tidewater", ("Tidewater", STUDIO))
    shelf.copy(tag, DEMOS, "Tidewater", group, tier=None)
    if beside:
        shelf.copy("Tidewater (Super Deluxe Edition)", STUDIO, "Tidewater (Alt)", group)
    shelf.step()
    assert shelf.names()[tag][1] == (None if shelf.node.fake and not beside else "Tidewater")
    shelf.stays()


@pytest.mark.parametrize("deluxe, one", [(NIGHT, False), (DEMOS + NIGHT[:2], True)])
def test_what_leaves_a_group_joins_a_card_of_its_songs(shelf, deluxe, one):
    group = shelf.group("Tidewater", ("Tidewater", STUDIO))
    shelf.copy("Kitchen Tapes", DEMOS, "Tidewater", group, tier=None)
    shelf.copy("Kitchen Tapes (Deluxe Edition)", deluxe)
    shelf.step()
    assert (shelf.album("Kitchen Tapes") == shelf.album("Kitchen Tapes (Deluxe Edition)")) == one
    shelf.stays()


@pytest.mark.parametrize("tier", [None, "overlap_verified"])
def test_a_tag_that_says_another_record_s_title_is_no_edition(shelf, tier):
    """A copy on the album's card by the first words of its tag, whose others
    are a record of its own with the very songs."""
    group = shelf.group("Tidewater", ("Tidewater", STUDIO))
    shelf.group("Night Boat", ("Night Boat", NIGHT))
    shelf.copy("Tidewater", STUDIO, "Tidewater", group)
    shelf.copy("Tidewater - Night Boat", NIGHT, "Tidewater (Night Boat)", group, tier=tier)
    shelf.step()
    shelf.node.whole_pass()
    assert shelf.names() == {"Tidewater": ("Tidewater", "Tidewater"), "Tidewater - Night Boat": ("Night Boat", "Night Boat")}
    shelf.stays()


def test_two_groups_of_one_name_are_told_apart_by_what_musicbrainz_says(shelf):
    """The better known has the name; the other its comment, on a node with no
    dump as on one with it."""
    s = shelf
    first = s.group("Oak Assembly", ("Oak Assembly", STUDIO))
    second = s.group("Oak Assembly", ("Oak Assembly", NIGHT), comment="green cover", kind="EP")
    s.copy("Oak Assembly", STUDIO, "Oak Assembly (2)", first)
    s.copy("Oak Assembly EP", NIGHT, "Oak Assembly", second)
    s.step()
    assert s.titles() == {"Oak Assembly": "Oak Assembly", "Oak Assembly EP": "Oak Assembly (green cover)"}
    s.stays()


@pytest.mark.parametrize("node", ["slices"], indirect=True)
def test_an_answer_of_before_the_comment_was_kept_leaves_the_slices_word(shelf):
    """NULL is an answer that says nothing of it (a node of before delta 146),
    '' one that says there is none; neither asks MusicBrainz anew."""
    s = shelf
    first = s.group("Oak Assembly", ("Oak Assembly", STUDIO))
    second = s.group("Oak Assembly", ("Oak Assembly", NIGHT), comment="green cover", kind="EP")
    s.copy("Oak Assembly", STUDIO, group=first)
    s.copy("Oak Assembly EP", NIGHT, "Oak Assembly (Alt)", second)
    s.step()
    named = {"Oak Assembly": "Oak Assembly", "Oak Assembly EP": "Oak Assembly (green cover)"}
    assert s.titles() == named
    s.cur.execute("SELECT mbid::text, comment FROM mbws_release_groups")
    assert {r["mbid"]: r["comment"] for r in s.cur.fetchall()} == {first: "", second: "green cover"}
    s.cur.execute("UPDATE mbws_release_groups SET comment = NULL")
    asked = len(s.node.fake.asked)
    s.stays()
    assert s.titles() == named and len(s.node.fake.asked) == asked


# -- the rows that stand in the way --------------------------------------------------

def test_three_records_of_one_title_have_three_cards(shelf):
    """The third stood on the second's "(Alt)" card, under its group."""
    s = shelf
    known = [s.group("Tidewater", ("Tidewater", songs), comment=c) for songs, c in ((STUDIO, None), (NIGHT, "night"), (DAWN, "dawn"))]
    s.copy("Tidewater", STUDIO, "Tidewater", known[0])
    s.copy("Tidewater [Alfa 12]", NIGHT, "Tidewater (Alt)", known[1])
    s.node.bring(BAND, "Tidewater", DAWN, folder="another one")
    s.cur.execute("UPDATE album_variants SET album_id = %s WHERE directory_path LIKE '%%another one'",
                  (s.album("Tidewater [Alfa 12]"),))
    s.step()
    s.node.whole_pass()
    s.cur.execute("""SELECT al.title, left(t.title, 7) AS song, g.comment, count(*) AS n FROM media_files f
                       JOIN album_variants v ON v.id = f.album_variant_id JOIN albums al ON al.id = v.album_id
                       JOIN tracks t ON t.id = f.track_id JOIN mb_release_group g ON g.gid = al.musicbrainz_id
                      WHERE t.title ~ '^(Lantern|Rooster)' GROUP BY 1, 2, 3 ORDER BY 1""")
    assert [tuple(r.values()) for r in s.cur.fetchall()] == [
        ("Tidewater (dawn)", "Rooster", "dawn", len(DAWN)), ("Tidewater (night)", "Lantern", "night", len(NIGHT))]
    s.cur.execute("SELECT count(*) AS n FROM albums a WHERE EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = a.id)")
    assert s.cur.fetchone()["n"] == 3
    s.stays()


def test_an_album_has_its_group_s_name_in_the_pass_that_gives_it_the_group(shelf):
    """On the card of another record called as the band, though its files are
    of a box; the residue's tier, behind all others, finds the album."""
    s = shelf
    named = s.group(BAND, (BAND, NIGHT), comment="the white one")
    s.group(BAND, (f"{BAND} in Stereo", STUDIO, NIGHT, DAWN, DEMOS), comment="box set")
    s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Tidewater (24 BIT Remastered)", STUDIO, BAND, named, tier=None)
    s.cur.execute("""UPDATE album_variants SET positional_bound = true,
                            release_mbid = (SELECT gid FROM mb_release WHERE name = %s)""", (f"{BAND} in Stereo",))
    s.step()
    assert s.names() == {"Tidewater (24 BIT Remastered)": ("Tidewater", "Tidewater")}
    s.stays()


def test_a_disc_s_mark_alone_makes_no_edition(editions):
    """"(CD1)" of songs MusicBrainz lacks is no disc of the album beside it."""
    s = editions
    s.node.bring(BAND, "Tidewater", STUDIO)
    s.node.bring(BAND, "Tidewater (CD1)", DEMOS)
    s.node.whole_pass()
    assert s.names()["Tidewater"] == ("Tidewater", "Tidewater")
    title, group = s.names()["Tidewater (CD1)"]
    assert group is None and title != "Tidewater" and s.album("Tidewater") != s.album("Tidewater (CD1)")
    s.stays()


def test_one_album_under_two_spellings_of_its_artist_is_one_card(shelf):
    """MusicBrainz knows the band by both and lacks the album."""
    s = shelf
    s.node._credits[BAND] = s.node.mb.artist(gid(f"artist {BAND}"), BAND, aliases=[f"{BAND} Band"])
    s.group("Lighthouse", ("Lighthouse", DAWN))
    s.copy("Lighthouse", DAWN)
    s.node.bring(BAND, "Tidewater", DEMOS, folder="one")
    s.node.bring(f"{BAND} Band", "Tidewater", DEMOS, folder="two")
    s.node.whole_pass()
    s.cur.execute("""SELECT al.title, ar.name, count(DISTINCT v.id) AS copies FROM albums al JOIN album_variants v ON v.album_id = al.id
                       JOIN album_artists aa ON aa.album_id = al.id AND aa.role = 'primary' JOIN artists ar ON ar.id = aa.artist_id
                      GROUP BY al.id, al.title, ar.name ORDER BY 1""")
    assert [tuple(r.values()) for r in s.cur.fetchall()] == [("Lighthouse", BAND, 1), ("Tidewater", BAND, 2)]


def _standing(s, title, group, imported):
    """A record he has no copy of, under the id of a name."""
    s.cur.execute("INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence, imported) "
                  "VALUES (%s, %s, %s, 'overlap_verified', %s)", (str(album_uuid(title, BAND)), title, group, imported))
    s.cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT %s, id, 'primary' FROM artists WHERE name = %s",
                  (str(album_uuid(title, BAND)), BAND))


def test_a_record_another_node_gave_keeps_its_name(editions):
    """The edition of his takes the next name it has."""
    s = editions
    other = s.group("Tidewater", ("Tidewater", DAWN), comment="another")
    s.copy("Tidewater", STUDIO, "Tidewater (Alt)", s.tide)
    _standing(s, "Tidewater", other, True)
    s.step()
    assert s.titles()["Tidewater"] != "Tidewater"
    s.cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (str(album_uuid("Tidewater", BAND)),))
    assert s.cur.fetchone()["g"] == other
    s.stays()


@pytest.mark.parametrize("known", ["the seed", "another node"])
def test_a_row_known_elsewhere_by_its_id_keeps_it_when_its_copies_move(shelf, known):
    """The name it has is another copy's, which comes to it."""
    s = shelf
    tide = s.group("Tidewater", ("Tidewater", STUDIO), ("Tidewater (Night Sessions)", NIGHT))
    s.copy("Tidewater (Night Sessions)", NIGHT, "aside", tide)
    s.copy("Tidewater", STUDIO, "Tidewater (Alt)", tide)
    s.card("Tidewater (Night Sessions)", "Tidewater", tide)
    row = s.album("Tidewater (Night Sessions)")
    if known == "the seed":
        s.cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (row,))
    else:
        s.cur.execute("UPDATE albums SET imported = TRUE WHERE id = %s", (row,))
    n = s.live("Tidewater")
    s.step()
    assert s.titles() == {t: t for t in ("Tidewater", "Tidewater (Night Sessions)")}
    assert s.album("Tidewater") == row == str(album_uuid("Tidewater", BAND))
    assert s.life("Tidewater")["evenings"] == [f"evening {n}"] and s.astray() == []
    if known == "the seed":
        s.cur.execute("SELECT album_id::text AS a FROM seed_picks")
        assert [r["a"] for r in s.cur.fetchall()] == [row]
    s.stays()


def test_a_row_known_elsewhere_keeps_the_name_it_has(shelf):
    """His one edition would be called as its group: the row stays what it is."""
    s = shelf
    tide = s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Tidewater", STUDIO, "Tidewater (Remaster)", tide)
    row = s.album("Tidewater")
    s.cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (row,))
    s.step()
    assert s.titles() == {"Tidewater": "Tidewater (Remaster)"} and s.album("Tidewater") == row
    s.stays()


def test_a_row_known_elsewhere_is_of_its_group_with_no_copy_too(shelf):
    """The one copy on it has another record's songs: it leaves, and the row
    is the listed record it stands for elsewhere."""
    s = shelf
    tide = s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Kitchen Tapes", DEMOS, "Tidewater", tide, tier=None)
    row = s.album("Kitchen Tapes")
    s.cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (row,))
    s.step()
    assert s.names() == {"Kitchen Tapes": ("Kitchen Tapes", None)}
    s.cur.execute("SELECT id::text AS id, title, musicbrainz_id::text AS grp FROM albums WHERE id = (SELECT album_id FROM seed_picks)")
    assert dict(s.cur.fetchone()) == {"id": row, "title": "Tidewater", "grp": tide}
    s.stays()


def test_a_listed_record_of_another_group_gives_his_card_its_name(editions):
    s = editions
    other = s.group("Tidewater", ("Tidewater", DAWN), comment="another", kind="EP")
    s.copy("Tidewater", STUDIO, "Tidewater (Alt)", s.tide)
    _standing(s, "Tidewater", other, False)
    s.step()
    assert s.names() == {"Tidewater": ("Tidewater", "Tidewater")}
    s.stays()


# -- a run cut short -------------------------------------------------------------------

def test_a_step_cut_short_is_whole_and_goes_on(node, monkeypatch):  # noqa: F811
    """An artist is one transaction: the one it failed at is as he was, all of
    him, the other is done, and the next run does the rest."""
    from canon import card_names
    ours, theirs = Shelf(node), Shelf(node, "Tin Choir")
    for s in (ours, theirs):
        tide = s.group("Tidewater", ("Tidewater", STUDIO), ("Tidewater (Night Sessions)", NIGHT))
        s.copy("Tidewater", STUDIO, "Tidewater (Alt)", tide)
        s.copy("Tidewater (Night Sessions)", NIGHT, "Tidewater", tide)
    write = card_names._write

    def cut(db, changes, cards):
        now = write(db, changes, cards)
        if changes[0].credit == BAND:
            raise OSError("the power went")
        return now
    monkeypatch.setattr(card_names, "_write", cut)
    was = ours.placed()
    ours.step()
    assert ours.placed() == was
    assert theirs.titles() == {t: t for t in ("Tidewater", "Tidewater (Night Sessions)")}
    monkeypatch.setattr(card_names, "_write", write)
    ours.step()
    assert ours.titles() == theirs.titles()
    ours.stays()


def test_a_step_that_dies_leaves_no_card_without_its_genres(node, monkeypatch):  # noqa: F811
    """A node switched off between two artists goes on with the second: the
    first is dealt, and nothing comes to him again."""
    from canon import card_names
    ours, theirs = Shelf(node), Shelf(node, "Tin Choir")
    groups = []
    for s in (ours, theirs):
        groups.append(s.group("Tidewater", ("Tidewater", STUDIO), ("Tidewater (Night Sessions)", NIGHT)))
        s.copy("Tidewater", STUDIO, "Tidewater", groups[-1])
        s.copy("Tidewater (Night Sessions)", NIGHT)
        s.cur.execute("UPDATE album_variants SET album_id = %s WHERE raw_title = 'Tidewater (Night Sessions)' AND raw_artist = %s",
                      (s.album("Tidewater"), s.band))
    node.cur.execute("INSERT INTO mb_genre (id, gid, name) VALUES (9001, %s, 'dub') ON CONFLICT DO NOTHING", (gid("dub"),))
    node.cur.execute("INSERT INTO mb_tag (id, name) VALUES (9001, 'dub') ON CONFLICT DO NOTHING")
    node.cur.execute("""INSERT INTO mb_release_group_tag (release_group, tag, count)
                        SELECT id, 9001, 5 FROM mb_release_group WHERE gid = ANY(%s::uuid[])""", (groups,))
    write, done = card_names._write, []

    class Off(BaseException):
        """No handler of an error is run."""

    def until_it_is_off(db, changes, cards):
        if done:
            raise Off
        done.append(changes[0].credit)
        return write(db, changes, cards)
    monkeypatch.setattr(card_names, "_write", until_it_is_off)
    with pytest.raises(Off):
        ours.step()
    node.cur.execute("""SELECT al.title, array_agg(ge.name) FILTER (WHERE g.source = 'mb') AS mb
                          FROM albums al JOIN album_artists aa ON aa.album_id = al.id JOIN artists ar ON ar.id = aa.artist_id
                          LEFT JOIN album_genres g ON g.album_id = al.id LEFT JOIN genres ge ON ge.id = g.genre_id
                         WHERE ar.name = %s AND EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)
                         GROUP BY al.id ORDER BY 1""", tuple(done))
    assert [(r["title"], [g.lower() for g in r["mb"] or []]) for r in node.cur.fetchall()] == [
        ("Tidewater", ["dub"]), ("Tidewater (Night Sessions)", ["dub"])]


def test_the_step_wakes_only_whose_cards_a_node_without_the_dump_would_change(node):  # noqa: F811
    ours, theirs = Shelf(node), Shelf(node, "Tin Choir")
    for s, title in ((ours, "Tidewater (Alt)"), (theirs, "Tidewater")):
        tide = s.group("Tidewater", ("Tidewater", STUDIO))
        s.copy("Tidewater", STUDIO, title, tide)
    node.cur.execute("UPDATE artists SET last_mb_sync = now()")
    import db_migrate
    st = db_migrate._name_cards()
    node.cur.execute("SELECT name FROM artists WHERE last_mb_sync IS NULL")
    assert [r["name"] for r in node.cur.fetchall()] == ([BAND] if node.fake else [])
    assert st["woken"] == bool(node.fake)
    assert ours.titles() == {"Tidewater": "Tidewater (Alt)" if node.fake else "Tidewater"}


# -- found by a tag ------------------------------------------------------------------

def test_an_album_is_found_by_its_files_tags_below_its_title(shelf, monkeypatch):
    from sqlalchemy import text
    from database import get_db_context
    from discovery_engine import _typed
    from routers import player
    s = shelf
    box = s.group("Lighthouse", ("Lighthouse", NIGHT, DAWN))
    s.copy("Lighthouse (Sunset)", NIGHT, "Lighthouse", box)
    s.copy("Lighthouse (Sunrise)", DAWN, "Lighthouse (Alt)", box)
    s.copy("Sunrise", STUDIO)
    s.step()

    def found(q, halves=False):
        typed = _typed(q)
        m = typed.album_halves("al") if halves else typed.album("al")
        with get_db_context() as db:
            return [r[0] for r in db.execute(text(
                f"SELECT al.title FROM albums al WHERE {m.retrieve} ORDER BY {m.order or m.score} DESC"), typed.params)]
    assert found("sunrise") == ["Sunrise", "Lighthouse"]
    assert found("lighthouse sunset") == ["Lighthouse"]
    assert found(f"{BAND} sunset", halves=True) == ["Lighthouse"]
    assert found("nobody") == []

    monkeypatch.setattr(player, "_play_album_rows", lambda album: album["album"])
    assert [player.play_album(player.PlayAlbumRequest(album_name=q)) for q in ("sunrise", "lighthouse sunset", "lighthouse")] == [
        "Sunrise", "Lighthouse", "Lighthouse"]


def test_a_namesake_of_an_album_he_has_is_not_offered(shelf):
    """Though each edition he has of it is called by its own name alone."""
    from discography import sync_artist_discography
    s = shelf
    s.group("Tidewater", ("Tidewater", STUDIO), ("Tidewater (Night Sessions)", NIGHT), ("Tidewater (Dawn Sessions)", DAWN))
    s.group("Tidewater", ("Tidewater", DEMOS), comment="demos")
    s.group("Lighthouse", ("Lighthouse", DAWN))
    for tag, songs in (("Tidewater (Night Sessions)", NIGHT), ("Tidewater (Dawn Sessions)", DAWN)):
        s.copy(tag, songs)
    s.node.whole_pass()
    assert s.names() == {t: (t, "Tidewater") for t in ("Tidewater (Night Sessions)", "Tidewater (Dawn Sessions)")}
    s.cur.execute("SELECT id::text AS id FROM artists WHERE name = %s", (BAND,))
    band = s.cur.fetchone()["id"]
    while sync_artist_discography(band, BAND)["status"] == "waiting" and drain():
        pass
    s.cur.execute("SELECT title FROM albums a WHERE NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = a.id)")
    assert [r["title"] for r in s.cur.fetchall()] == ["Lighthouse"]


def test_the_group_s_tile_has_the_group_s_name(editions):
    """Though no edition of his is called by it alone."""
    from release_groups import collapse_to_groups
    s = editions
    s.copy("Tidewater (Night Sessions)", NIGHT, "Tidewater (Night Sessions)", s.tide)
    s.copy("Tidewater (Day Sessions)", STUDIO, "Tidewater (Day Sessions)", s.tide)
    s.cur.execute("SELECT id::text AS id, title, musicbrainz_id::text AS mbid FROM albums ORDER BY title")
    rows = [dict(r) for r in s.cur.fetchall()]
    (tile,) = collapse_to_groups(rows)
    assert (tile["title"], tile["edition_count"]) == ("Tidewater", 2)
    (alone,) = collapse_to_groups(rows[:1])
    assert alone["title"] == "Tidewater (Day Sessions)"


def test_a_picks_tracklist_is_the_release_most_like_its_copy():
    from discography import _pick_order

    def release(mbid, *songs):
        return {"release_mbid": mbid, "tracks": [
            {"recording_mbid": s, "length_ms": 1000, "title": s, "disc": 1, "position": n} for n, s in enumerate(songs, 1)]}
    album, box = release("a", *"abcd"), release("b", *"abcdefghijkl")
    assert _pick_order([box, album], frozenset("abcde"))[0] is album
    assert _pick_order([album, box], frozenset("abcdefghij"))[0] is box


# -- a record's name is given on four songs of five (CANON-FLOOR-1) ---------------------

def part(n) -> list:
    """Ten songs, the first `n` of them STUDIO's."""
    return STUDIO[:n] + [(f"Reel {i}", 331 + 13 * i) for i in range(10 - n)]


OTHERWISE = (("The Legendary Oak Assembly", BAND, 6), ("Ultimate Oak", BAND, 5), ("Best Ever: Ship of Memories CD2", "White Quay", 6),
             ("Quayside Tales", "Many Quayside Tales, Vol. 1", 5), ("Harbour / Night Bus", "Night Bus", 2),
             ("I Love Harbour", "Shoo Shoo / I Love Harbour", 5), ("Robin of the Quay", "Songs", 0),
             ("Concertos Nos. 4 & 5, Vol. 1", "Concertos Nos. 1 & 2, Vol. 2", 0), ("Лучшее (CD1)", "Лучшие песни, часть 2", 7))


@pytest.mark.parametrize("tag, record, n", OTHERWISE)
def test_a_record_of_some_of_his_songs_does_not_name_the_card(shelf, tag, record, n):
    """A slice may lack the release that has the rest: there it stays."""
    s = shelf
    group = s.group(record, (record, STUDIO))
    s.copy(tag, part(n), record, group)
    s.step()
    assert s.names() == {tag: (record, record) if s.node.fake else (tag, None)}
    s.stays()


@pytest.mark.parametrize("tag, record, n", (
    ("Ballads 1", "Ballads 1 & 2", 5), ("Tidewater CDS", "Tidewater", 5), ("Tidewater (ZL 37.391)", "Tidewater", 5),
    ("Tidewater, or: The Quay", "Tidewater", 5), ("Harbour Songs", "Tidewater", 8)))
def test_a_record_of_its_name_or_of_its_songs_names_the_card(shelf, tag, record, n):
    s = shelf
    s.copy(tag, part(n), record, s.group(record, (record, STUDIO)))
    s.step()
    assert s.names() == {tag: (record, record)}
    s.stays()


REELS = [(f"Reel {i}", 331 + 13 * i) for i in range(10)]
SMALL = [STUDIO[i] for i in (6, 2, 8, 0, 4, 9, 1, 7, 3, 5)]
WHOLE = {"bonus songs behind it": (True, STUDIO + REELS[:5]), "a song before it": (True, REELS[:1] + STUDIO + REELS[1:5]),
         "a folder of extras": (True, STUDIO, REELS[:4]), "a small best-of in a larger": (False, SMALL + REELS[:5]),
         "no track numbers": (False, STUDIO + REELS[:5])}


@pytest.mark.parametrize("first", ("the deal", "a tier"))
@pytest.mark.parametrize("shape", list(WHOLE))
def test_a_release_that_stands_whole_names_the_card(shelf, shape, first):
    """Two of three of its songs or so are the record's, which is there from the
    first to the last. A larger best-of has a small one's songs in an order of
    its own; and files with no number say no order."""
    s = shelf
    stands, *folders = WHOLE[shape]
    if s.node.fake and not stands and first == "a tier":
        pytest.skip("there a tier's gates are all that is asked")
    group = s.group("Tidewater", ("Tidewater", STUDIO))
    for i, songs in enumerate(folders):
        s.node.bring(BAND, "Hochwasser", songs, folder=f"set/{i}")
    if shape == "no track numbers":
        s.cur.execute("UPDATE media_files SET track_number = NULL")
    if first == "the deal":
        s.card("Hochwasser", "Tidewater", group)
        s.step()
    s.node.canon()
    assert s.names() == {"Hochwasser": ("Tidewater", "Tidewater") if stands or s.node.fake else ("Hochwasser", None)}
    assert s.settled()
    s.stays()


@pytest.mark.parametrize("before", ("nothing", "the group it has"))
@pytest.mark.parametrize("shape", ("a disc of a set of two", "extras in the folder beside"))
def test_the_positional_tier_gives_no_name_the_deal_would_take(shelf, shape, before):
    """Every position of one copy is the release's; its album has the songs of
    the other too, and was given the group at each pass and lost it."""
    s = shelf
    whole = shape == "extras in the folder beside"
    group = s.group("Tidewater", ("Tidewater", STUDIO) if whole else ("Tidewater", STUDIO, NIGHT + REELS[8:]))
    beside = REELS[:4] if whole else NIGHT[:3] + REELS[:7]
    tags = ("Hochwasser", "Hochwasser") if whole else ("Hochwasser (CD1)", "Hochwasser (CD2)")
    for i, (tag, songs) in enumerate(zip(tags, (STUDIO, beside))):
        s.node.bring(BAND, tag, [(f"{t}s", sec) for t, sec in songs], folder=f"set/{i}")
    # by whose MBID the tier finds the release
    s.group("Low Tide", ("Low Tide", DAWN))
    s.node.bring(BAND, "Low Tide", DAWN)
    if before == "the group it has":
        s.node.canon()
        s.cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'positional' WHERE title LIKE 'Hoch%%' OR title = 'Tidewater'", (group,))
        s.cur.execute("UPDATE album_variants SET positional_bound = TRUE WHERE directory_path LIKE '%%set/0'")
        s.cur.execute("UPDATE artists SET last_mb_sync = now()")
        s.step()
    s.node.canon()
    s.node.canon()      # the first makes one card of two discs
    named = {tag: ("Tidewater", "Tidewater") if whole or s.node.fake else ("Hochwasser", None) for tag in tags}
    assert {t: n for t, n in s.names().items() if t != "Low Tide"} == named
    assert s.settled()
    s.stays()


def test_a_release_not_here_yet_takes_no_name_away(shelf):
    """A node fed by slices has one release of the group's three, a third of
    the album on it, and says nothing. Where the dump is, there are no more."""
    s = shelf
    s.copy("Harbour Songs", STUDIO, "Tidewater", s.group("Tidewater", ("Tidewater (Promo)", STUDIO[:3])))
    was = s.rows()
    s.step()
    s.node.whole_pass()
    if s.node.fake:
        assert s.rows() == was
    assert s.names() == {"Harbour Songs": ("Tidewater", "Tidewater") if s.node.fake else ("Harbour Songs", None)}


@pytest.mark.parametrize("who", ("user", "ai", "the seed", "another node"))
def test_a_name_given_by_hand_or_known_elsewhere_stays(shelf, who):
    s = shelf
    group = s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Harbour Songs", part(3), "Tidewater", group, tier=who if who in ("user", "ai") else "overlap_verified")
    if who == "the seed":
        s.cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (s.album("Harbour Songs"),))
    elif who == "another node":
        s.cur.execute("UPDATE albums SET imported = TRUE")
    s.step()
    assert s.names() == {"Harbour Songs": ("Tidewater", "Tidewater")}
    s.stays()


def test_the_record_that_is_its_own_names_it_instead(shelf):
    s = shelf
    best = s.group("The Very Best", ("The Very Best", STUDIO[:7] + NIGHT))
    s.group("Jump: The Best of Oak", ("Jump: The Best of Oak", STUDIO))
    s.copy("Jump - Very Best Of", STUDIO, "The Very Best", best)
    s.step()
    assert s.names()["Jump - Very Best Of"][1] == "Jump: The Best of Oak"
    s.stays()


def test_of_two_copies_on_a_card_the_record_s_own_stays(shelf):
    s = shelf
    group = s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Tidewater", STUDIO, "Tidewater", group)
    s.copy("Harbour Songs", part(6), "aside")
    s.cur.execute("UPDATE album_variants SET album_id = %s WHERE album_id = %s", (s.album("Tidewater"), s.album("Harbour Songs")))
    n = s.live("Tidewater")
    s.step()
    assert s.names() == {"Tidewater": ("Tidewater", "Tidewater"),
                         "Harbour Songs": ("Tidewater (Harbour Songs)", "Tidewater") if s.node.fake else ("Harbour Songs", None)}
    assert s.life("Tidewater")["evenings"] == [f"evening {n}"] and s.astray() == []
    s.stays()


def test_what_a_card_has_is_there_when_the_record_goes(shelf):
    """What came with the record goes with it, its cover's address, genres and
    tracklist; it is one of those he lacks again. The songs are the same."""
    from canon.genres import derive_album_genres
    from db_pool import transaction
    from discography import sync_artist_discography
    from playback.queue import items_for_media_ids, rebind_origins
    s, tag = shelf, "The Legendary Oak Assembly"
    if s.node.fake:
        pytest.skip("there it stays")
    group = s.group(BAND, (BAND, STUDIO))
    s.cur.execute("INSERT INTO mb_genre (id, gid, name) VALUES (1, %s, 'Dub')", (gid("genre dub"),))
    s.cur.execute("INSERT INTO mb_tag (id, name) VALUES (1, 'dub')")
    s.cur.execute("INSERT INTO mb_release_group_tag (release_group, tag, count) SELECT id, 1, 3 FROM mb_release_group")
    s.copy(tag, part(6))
    s.node.canon()
    assert s.names() == {tag: (tag, None)}      # as a first pass has it
    fresh = s.rows()
    s.card(tag, BAND, group)
    n = s.live(tag)
    cover = f"https://coverartarchive.org/release-group/{group}/front-500"
    s.cur.execute("UPDATE albums SET cover_url = %s", (cover,))
    with transaction() as cur:
        derive_album_genres(cur, [s.album(tag)])
    s.cur.execute("SELECT f.id FROM media_files f ORDER BY track_number")
    queue = items_for_media_ids([r["id"] for r in s.cur.fetchall()])
    page = s.page(tag)

    def genres() -> set:
        s.cur.execute("SELECT g.name FROM album_genres ag JOIN genres g ON g.id = ag.genre_id WHERE ag.album_id = %s", (s.album(tag),))
        return {r["name"].lower() for r in s.cur.fetchall()}
    assert "dub" in genres()
    s.step()
    assert s.names() == {tag: (tag, None)} and s.album(tag) == str(album_uuid(tag, BAND))
    assert s.life(tag) == {"rating": n, "cover": None, "about": [f"about {n}"], "refused": [str(n)], "evenings": [f"evening {n}"]}
    assert "dub" not in genres() and s.page(tag) == page and s.astray() == []
    assert rebind_origins(queue) == [None] * 10
    assert [{**r, "release_year": None} for r in s.rows()] == fresh       # the year is the tags'
    s.cur.execute("SELECT count(*) FILTER (WHERE completed) AS n FROM listening_history h JOIN media_files f ON f.track_id = h.track_id")
    assert s.cur.fetchone()["n"] == 10
    s.cur.execute("SELECT id::text AS id FROM artists WHERE name = %s AND last_album_sync IS NULL", (BAND,))
    sync_artist_discography(s.cur.fetchone()["id"], BAND)
    s.cur.execute("SELECT title, musicbrainz_id::text AS grp FROM albums al "
                  "WHERE NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)")
    assert [dict(r) for r in s.cur.fetchall()] == [{"title": BAND, "grp": group}]
    s.stays()


@pytest.mark.parametrize("n, named", ((7, False), (8, True)))
def test_the_canon_gives_no_name_the_deal_would_take(shelf, n, named):
    """The songs are MusicBrainz's either way, but for those it has not."""
    s = shelf
    s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Harbour Songs", part(n))
    s.node.canon()
    assert s.names() == {"Harbour Songs": ("Tidewater", "Tidewater") if named or s.node.fake else ("Harbour Songs", None)}
    assert sum(r["recording_mbid"] is not None for r in s.rows()) == n and s.settled()
    s.stays()


@pytest.mark.parametrize("n, take", ((7, "Harbour"), (8, "Tidewater")))
def test_the_songs_of_a_record_refused_are_what_they_are_without_it(shelf, n, take):
    """Of two takes of a song the album's own is the one of its record, though a
    single has one nearer in length."""
    s = shelf
    if s.node.fake:
        pytest.skip("there no record is refused")
    album = [(t, sec + 3 * (t == "Harbour")) for t, sec in STUDIO]
    groups = {"Tidewater": s.group("Tidewater", ("Tidewater", album)),
              "Harbour": s.group("Harbour", ("Harbour", [x for x in STUDIO if x[0] == "Harbour"]), kind="Single")}
    s.copy("Songs of the Quay", part(n))
    s.node.canon()
    s.cur.execute("SELECT f.recording_mbid::text AS r FROM media_files f JOIN tracks t ON t.id = f.track_id WHERE t.title = 'Harbour'")
    assert s.cur.fetchone()["r"] == gid(f"{groups[take]}/{take}/Harbour")
    assert s.names()["Songs of the Quay"][1] == ("Tidewater" if n == 8 else None)
    s.stays()


def test_songs_spelt_otherwise_in_another_order_are_counted_by_what_they_are_found_to_be(shelf):
    """Before their recordings are on the files, neither title nor place says it."""
    s = shelf
    s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Songs of the Quay", [(f"{t}s", sec) for t, sec in reversed(STUDIO)])
    s.node.canon()
    assert s.names()["Songs of the Quay"][1] == "Tidewater" and s.settled()
    s.stays()


def test_songs_of_guests_are_the_album_s(shelf):
    """Of his own there are half."""
    s = shelf
    group = s.group("Tidewater", ("Tidewater", STUDIO))
    s.node.bring(BAND, "Harbour Duets", [(*x, "Nora Quill") if i % 2 else x for i, x in enumerate(STUDIO)], album_artist=BAND)
    s.card("Harbour Duets", "Tidewater", group)
    s.step()
    assert s.names() == {"Harbour Duets": ("Tidewater", "Tidewater")}
    s.stays()


def test_a_disc_of_a_box_is_of_the_box(shelf):
    s = shelf
    box = s.group("The Oak Years", ("The Oak Years", STUDIO, DEMOS, NIGHT))
    s.copy("Kitchen Sketches", DEMOS, "The Oak Years", box)
    s.step()
    assert s.names()["Kitchen Sketches"][1] == "The Oak Years"
    s.stays()


@pytest.mark.parametrize("n", (6, 8))
def test_a_copy_beside_one_of_a_record_is_asked_by_its_own_songs(shelf, n):
    """The one beside has the record under another name than MusicBrainz's."""
    s = shelf
    group = s.group("Tidewater", ("Tidewater", STUDIO))
    s.copy("Hochwasser", STUDIO, "Hochwasser", group)
    s.cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (s.album("Hochwasser"),))
    s.copy("Hochwasser (Deluxe Edition)", part(n))
    s.node.canon()
    assert s.names()["Hochwasser (Deluxe Edition)"][1] == ("Tidewater" if n == 8 else None)
    assert s.names()["Hochwasser"][1] == "Tidewater" and s.settled()
    s.stays()


def test_a_pass_that_leaves_the_arriving_albums_names_a_record_beside_its_deluxe_as_a_scan_does(shelf):
    """B-691: the deluxe's tags count its songs through both discs, "of 15" on
    a disc of ten; it lacks nothing, and both kinds of pass deal it. Left out
    of the one as an album on its way, it gave the plain title to the box
    beside it, until a Scan took it back."""
    from canon import content
    s, box, deluxe = shelf, "Tidewater (Limited Box Set Edition)", "Tidewater (Anniversary Edition)"
    s.group("Tidewater", ("Tidewater", STUDIO), (deluxe, STUDIO, DEMOS[:5]))
    s.copy(box, STUDIO)
    s.copy(deluxe, STUDIO + DEMOS[:5])
    s.cur.execute("""UPDATE media_files SET track_total = 15, disc_total = 2, disc_number = 1 + (track_number > 10)::int,
                                            track_number = track_number - 10 * (track_number > 10)::int
                      WHERE raw_album = %s""", (deluxe,))
    s.node.canon()
    ids = {tag: (title, s.album(tag)) for tag, title in s.titles().items()}
    assert {t for t, _id in ids.values()} == {box, deluxe}
    for take_arriving in (False, True, False):
        s.cur.execute("UPDATE artists SET last_mb_sync = NULL")
        content.canonicalize_pending(take_arriving=take_arriving)
        assert {tag: (title, s.album(tag)) for tag, title in s.titles().items()} == ids
