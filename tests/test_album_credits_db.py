"""The album page names every artist of the album (ALBUM-CREDITS-1, B-278):
MusicBrainz's credit of its release group in the header, a row's own artists
where they are not the header's, and "Artists on this album" (the artist
page's Similar artists row). The credit is a local derived fact
(album_credits, credits.derive_album_credits): an artist it names is owned
and lists the album on his page, and nothing it does touches a file's
identity — no track_artists row, no binding.

On a real PostgreSQL built from the migrations — the module's scratch
database — with MusicBrainz faked (tests/mb_fakes.py); the names are made up.
Skipped without a cluster."""

import itertools
import select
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

psycopg2 = pytest.importorskip("psycopg2")
sqlalchemy = pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, drain  # noqa: E402

VA = "89ad4ac3-39f7-470e-963a-56509c546377"     # MusicBrainz's Various Artists
_mb_ids = itertools.count(5000)


def _gid() -> str:
    return str(uuid.uuid4())


class Node:
    """The scratch database as a node: MusicBrainz rows (the dump's, or a
    slice's), owned albums with their tracks' artists, and the composers
    their tags name."""

    def __init__(self, cur):
        self.cur = cur
        self.mb_artists = {}

    def dump(self, held: bool) -> None:
        if held:
            self.cur.execute("INSERT INTO user_settings (key, value) VALUES "
                             "('musicbrainz.db_version', '\"20261201-000000\"') "
                             "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
        else:
            self.cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")

    def artist(self, name: str, mbid: str = None, bound: bool = False) -> str:
        """A local artist row of the identity rule's id; `bound`: its MBID
        bound to it (artist_mbids)."""
        from uuid_utils import artist_uuid
        aid = str(artist_uuid(name))
        self.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (aid, name))
        if bound:
            self.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                             "VALUES (%s, %s, 'name_exact')", (mbid, aid))
        return aid

    def _mb_artist(self, gid: str, name: str) -> int:
        if gid not in self.mb_artists:
            self.mb_artists[gid] = next(_mb_ids)
            self.cur.execute("INSERT INTO mb_artist (id, gid, name, sort_name) VALUES (%s, %s, %s, %s)",
                             (self.mb_artists[gid], gid, name, name))
        return self.mb_artists[gid]

    def group(self, title: str, credit: list) -> str:
        """MusicBrainz's rows of a group credited to `credit`: (credited
        name, mbid, MusicBrainz's name, join)."""
        cid = next(_mb_ids)
        self.cur.execute("INSERT INTO mb_artist_credit (id, name, artist_count) VALUES (%s, %s, %s)",
                         (cid, "".join(c[0] + c[3] for c in credit), len(credit)))
        for pos, (name, gid, mb_name, join) in enumerate(credit):
            self.cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name, "
                             "join_phrase) VALUES (%s, %s, %s, %s, %s)",
                             (cid, pos, self._mb_artist(gid, mb_name), name, join))
        rg = _gid()
        self.cur.execute("INSERT INTO mb_release_group (id, gid, name, artist_credit) VALUES (%s, %s, %s, %s)",
                         (next(_mb_ids), rg, title, cid))
        return rg

    def album(self, title: str, tracks: list, rg: str = None, owned: bool = True) -> tuple:
        """`tracks`: (title, primary names, featured names[, composer
        names]); returns (album id, [track ids])."""
        album = _gid()
        self.cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, %s, %s)", (album, title, rg))
        variant = None
        if owned:
            self.cur.execute("INSERT INTO album_variants (album_id, directory_path, raw_title) "
                             "VALUES (%s, %s, %s) RETURNING id", (album, f"/music/{title}", title))
            variant = self.cur.fetchone()[0]
        tids = []
        for n, t in enumerate(tracks, start=1):
            ttitle, primary, featured = t[0], t[1], t[2]
            composers = t[3] if len(t) > 3 else []
            tid = _gid()
            tids.append(tid)
            self.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, ttitle))
            for role, names in (("primary", primary), ("featured", featured)):
                for name in names:
                    self.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, %s)",
                                     (tid, self.artist(name), role))
            for pos, name in enumerate(composers):
                self.cur.execute("INSERT INTO track_credits (track_id, role, artist_id, source, position) "
                                 "VALUES (%s, 'composer', %s, 'tag', %s)", (tid, self.artist(name), pos))
            if owned:
                self.cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, sample_rate, "
                                 "bit_depth, duration_seconds, track_number, disc_number) "
                                 "VALUES (%s, %s, %s, 44100, 16, 200, %s, 1)",
                                 (tid, variant, f"/music/{title}/{n:02d}.flac", n))
            else:
                self.cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms) "
                                 "VALUES (%s, %s, 1, %s, 200000)", (album, tid, n))
        return album, tids

    def count(self, table: str) -> int:
        self.cur.execute(f"SELECT count(*) FROM {table}")
        return self.cur.fetchone()[0]


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE album_credits, track_credits, artist_mbids, mbws_waiters CASCADE")
        n = Node(cur)
        n.dump(True)
        yield n
    conn.close()
    pool.closeall()
    engine.dispose()


def _derive(*albums) -> int:
    import credits
    done = credits.derive_album_credits(albums)
    assert done.failed == []
    return len(done.changed)


def _page(album):
    from routers.albums import get_album
    return get_album(album, variant_id=None)


def _header(page) -> str:
    return "".join(h["name"] + h["join"] for h in page["credit"])


def _row(page) -> list:
    return [a["name"] for a in page["artists"]]


def _lines(page) -> list:
    out = []
    for t in page["tracks"]:
        a = t["artists"]
        out.append(None if a is None else " & ".join(a["primary"])
                   + (" feat. " + ", ".join(a["featured"]) if a["featured"] else ""))
    return out


# ─── rule 2, 3, 4, 5: a credit of two, the second on none of the tracks ──

def test_the_header_writes_the_groups_credit_and_a_credited_artist_on_no_track_is_owned(node):
    from routers.artists import get_artist
    from sql_queries import ARTIST_OWNED
    rich, morrow = _gid(), _gid()
    morrow_id = node.artist("Kael Morrow", morrow, bound=True)     # bound under MusicBrainz's spelling
    rg = node.group("Salt Flats", [("Vela Strand", rich, "Vela Strand", " & "),
                                   ("K. Morrow", morrow, "Kael Morrow", "")])
    album, _ = node.album("Salt Flats", [("Tide", ["Vela Strand"], []), ("Glass", ["Vela Strand"], [])], rg)
    before = (node.count("track_artists"), node.count("artist_mbids"), node.count("tracks"))
    node.cur.execute(f"SELECT {ARTIST_OWNED} FROM artists a WHERE a.id = %s", (morrow_id,))
    assert node.cur.fetchone()[0] is False

    assert _derive(album) == 1
    page = _page(album)
    assert _header(page) == "Vela Strand & K. Morrow"
    assert [h["id"] for h in page["credit"]] == [node.artist("Vela Strand"), morrow_id]
    # every row by the same one of the header's two: the rows say nothing
    # (the design session's word, 2026-12-07)
    assert _lines(page) == [None, None]
    assert _row(page) == ["Vela Strand", "Kael Morrow"]
    assert all(a["is_owned"] for a in page["artists"])
    # rule 1: nothing about a file's identity moved
    assert (node.count("track_artists"), node.count("artist_mbids"), node.count("tracks")) == before
    # rule 5: he is owned, and his page lists the album as his
    node.cur.execute(f"SELECT {ARTIST_OWNED} FROM artists a WHERE a.id = %s", (morrow_id,))
    assert node.cur.fetchone()[0] is True
    shelf = get_artist(morrow_id, sort="release_year", mbid=None)["albums"]
    assert [(a["title"], a["is_primary"]) for a in shelf] == [("Salt Flats", True)]
    assert get_artist(morrow_id, sort="release_year", mbid=None)["discography_pending"] is False
    # idempotent: the same facts write nothing
    assert _derive(album) == 0


def test_rows_whose_artists_are_the_headers_say_nothing_and_a_guest_reads_feat(node):
    a, o = _gid(), _gid()
    rg = node.group("Long Light", [("Nordvik", a, "Nordvik", " & "), ("Harbour Strings", o, "Harbour Strings", "")])
    album, _ = node.album("Long Light", [
        ("One", ["Nordvik"], ["Harbour Strings"]),
        ("Two", ["Nordvik"], ["Harbour Strings"]),
        ("Bonus", ["Nordvik"], []),
        ("Duet", ["Nordvik", "Ama Ivers"], ["Harbour Strings", "Teo Lunde"])], rg)
    _derive(album)
    page = _page(album)
    assert _lines(page) == [None, None, "Nordvik", "Nordvik & Ama Ivers feat. Harbour Strings, Teo Lunde"]
    # the header's first, then by tracks, ties in tracklist order
    assert _row(page) == ["Nordvik", "Harbour Strings", "Ama Ivers", "Teo Lunde"]


def test_a_named_credit_with_no_row_is_minted_by_the_identity_rule_and_no_binding(node):
    from uuid_utils import artist_uuid
    a, b = _gid(), _gid()
    rg = node.group("Field Notes", [("Ivo Brandt", a, "Ivo Brandt", " & "), ("M. Sato", b, "Mika Sato", "")])
    album, _ = node.album("Field Notes", [("I", ["Ivo Brandt"], [])], rg)
    _derive(album)
    node.cur.execute("SELECT name FROM artists WHERE id = %s", (str(artist_uuid("Mika Sato")),))
    assert node.cur.fetchone() == ("Mika Sato",)
    assert node.count("artist_mbids") == 0
    node.cur.execute("SELECT mbid::text FROM album_credits WHERE position = 1")
    assert node.cur.fetchone() == (b,)


def test_an_artist_only_the_credit_made_goes_with_it_and_one_known_otherwise_stays(node):
    from uuid_utils import artist_uuid
    a, b, c, d, e = _gid(), _gid(), _gid(), _gid(), _gid()
    old = node.group("Kept Apart", [("Ivo Brandt", a, "Ivo Brandt", " & "), ("Mika Sato", b, "Mika Sato", " & "),
                                    ("Rhea Voss", c, "Rhea Voss", " & "), ("Lio Kant", d, "Lio Kant", " & "),
                                    ("Nell Ardo", e, "Nell Ardo", "")])
    new = node.group("Kept Apart", [("Ivo Brandt", a, "Ivo Brandt", "")])
    album, _ = node.album("Kept Apart", [("I", ["Ivo Brandt"], [])], old)
    _derive(album)
    sato, voss = str(artist_uuid("Mika Sato")), str(artist_uuid("Rhea Voss"))
    kant, ardo = str(artist_uuid("Lio Kant")), str(artist_uuid("Nell Ardo"))
    brandt = node.artist("Ivo Brandt")
    node.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                     (c, voss))
    node.cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                     "VALUES (%s, %s, 0.5, 'lastfm')", (brandt, kant))
    node.cur.execute("INSERT INTO artist_members (compound_artist_id, member_artist_id) VALUES (%s, %s)",
                     (brandt, ardo))
    node.cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (new, album))
    _derive(album)
    # only the row nothing but the credit knew goes: an MBID, a similar edge,
    # a compound's membership keep theirs
    node.cur.execute("SELECT id::text FROM artists WHERE id IN (%s, %s, %s, %s) ORDER BY name",
                     (sato, voss, kant, ardo))
    assert [r[0] for r in node.cur.fetchall()] == [kant, ardo, voss]


def test_a_single_by_one_of_the_header_names_says_who_plays_it(node):
    """One track is no repetition: the uniform-rows rule needs two."""
    a, b = _gid(), _gid()
    rg = node.group("Lantern", [("Ida Wren", a, "Ida Wren", " & "), ("Oto Vale", b, "Oto Vale", "")])
    album, _ = node.album("Lantern", [("Lantern", ["Ida Wren"], [])], rg)
    _derive(album)
    assert _lines(_page(album)) == ["Ida Wren"]


def test_a_name_a_renamed_row_holds_is_that_artist_and_nothing_is_minted(node):
    """artists.name is unique and a canon rename keeps the id: the row that
    holds MusicBrainz's name is the artist, whatever its id was minted from
    (review round 1, H1: a mint by the identity rule's id met the name's
    uniqueness and failed the album's write every time)."""
    a, b = _gid(), _gid()
    renamed = _gid()
    node.cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Kael Morrow')", (renamed,))
    rg = node.group("Cold Harbour", [("Vela Strand", a, "Vela Strand", " & "),
                                     ("K. Morrow", b, "Kael Morrow", "")])
    album, _ = node.album("Cold Harbour", [("i", ["Vela Strand"], [])], rg)
    artists = node.count("artists")
    assert _derive(album) == 1
    assert [h["id"] for h in _page(album)["credit"]][1] == renamed
    assert node.count("artists") == artists


def test_a_performer_a_tag_spells_as_musicbrainz_does_is_the_credits_name(node):
    a, b = _gid(), _gid()
    rg = node.group("Tandem", [("Ora Lind", a, "Ora Lind", " & "), ("Ben Ytre", b, "Ben Ytre", "")])
    oddly = _gid()      # a performer's row whose id is not its name's (renamed)
    node.cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Ben Ytre')", (oddly,))
    album, tids = node.album("Tandem", [("i", ["Ora Lind"], [])], rg)
    node.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'featured')",
                     (tids[0], oddly))
    _derive(album)
    page = _page(album)
    assert page["credit"][1]["id"] == oddly and _lines(page) == [None]


# ─── a compilation ───────────────────────────────────────────────────────

def test_various_artists_is_text_every_row_names_its_artist_and_the_row_holds_them_all(node):
    rg = node.group("Night Ferry", [("Various Artists", VA, "Various Artists", "")])
    album, _ = node.album("Night Ferry", [
        ("A", ["Marrow Lune"], []), ("B", ["Okkerlund"], ["Delphine Okoro"]),
        ("C", ["Tessa Varga"], []), ("D", ["Okkerlund"], [])], rg)
    _derive(album)
    page = _page(album)
    assert page["credit"] == [{"id": None, "name": "Various Artists", "join": ""}]
    assert _lines(page) == ["Marrow Lune", "Okkerlund feat. Delphine Okoro", "Tessa Varga", "Okkerlund"]
    assert _row(page) == ["Okkerlund", "Marrow Lune", "Delphine Okoro", "Tessa Varga"]
    assert page["genres"] == []                  # Various Artists lends no genres


def test_a_single_artist_album_draws_no_row(node):
    a = _gid()
    rg = node.group("Solo", [("Lin Arden", a, "Lin Arden", "")])
    album, _ = node.album("Solo", [("x", ["Lin Arden"], []), ("y", ["Lin Arden"], [])], rg)
    _derive(album)
    page = _page(album)
    assert _header(page) == "Lin Arden" and page["artists"] == [] and _lines(page) == [None, None]


# ─── classical: Q1's composer test, rule 8 ───────────────────────────────

def test_a_composer_before_the_semicolon_the_tags_name_leaves_the_header_and_keeps_his_line(node):
    from routers.artists import get_artist
    comp, perf = _gid(), _gid()
    rg = node.group("Partitas", [("J. Halvorsen", comp, "Johan Halvorsen", "; "),
                                 ("Ines Calder", perf, "Ines Calder", "")])
    composer_id = node.artist("Johan Halvorsen", comp, bound=True)
    album, _ = node.album("Partitas", [("I", ["Ines Calder"], [], ["Johan Halvorsen"]),
                                       ("II", ["Ines Calder"], [], ["Johan Halvorsen"])], rg)
    _derive(album)
    page = _page(album)
    assert _header(page) == "Ines Calder"
    assert [c["name"] for c in page["composers"]] == ["Johan Halvorsen"]
    assert page["artists"] == [] and _lines(page) == [None, None]
    # his album stands on Composed, not on Albums
    his = get_artist(composer_id, sort="release_year", mbid=None)
    assert his["albums"] == [] and [a["title"] for a in his["composed"]] == ["Partitas"]


def test_a_semicolon_credit_stays_whole_where_the_tags_name_no_composer_or_he_performs(node):
    comp, perf = _gid(), _gid()
    rg = node.group("Passages", [("Arvo Delle", comp, "Arvo Delle", "; "), ("Mara Quist", perf, "Mara Quist", "")])
    node.artist("Arvo Delle", comp, bound=True)
    untagged, _ = node.album("Passages", [("I", ["Mara Quist"], [])], rg)
    _derive(untagged)
    assert _header(_page(untagged)) == "Arvo Delle; Mara Quist"

    rg2 = node.group("Own Works", [("Arvo Delle", comp, "Arvo Delle", "; "), ("Mara Quist", perf, "Mara Quist", "")])
    performs, _ = node.album("Own Works", [("I", ["Arvo Delle"], ["Mara Quist"], ["Arvo Delle"])], rg2)
    _derive(performs)
    page = _page(performs)
    assert _header(page) == "Arvo Delle; Mara Quist"
    assert page["composers"] == []             # rule 8: he is the album's own artist


def test_the_last_name_dropped_leaves_the_previous_one_without_a_join(node):
    p, c = _gid(), _gid()
    rg = node.group("Reverse", [("Ola Brenn", p, "Ola Brenn", " / "), ("Pia Moss", c, "Pia Moss", "; "),
                                ("Ruth Kane", _gid(), "Ruth Kane", "")])
    node.artist("Pia Moss", c, bound=True)
    album, _ = node.album("Reverse", [("I", ["Ola Brenn", "Ruth Kane"], [], ["Pia Moss"])], rg)
    _derive(album)
    assert _header(_page(album)) == "Ola Brenn / Ruth Kane"


def test_a_singer_songwriters_record_has_no_composer_line_but_a_cover_keeps_its_own(node):
    a = _gid()
    rg = node.group("Hearth", [("Juno Reyes", a, "Juno Reyes", "")])
    album, _ = node.album("Hearth", [("Own", ["Juno Reyes"], [], ["Juno Reyes"]),
                                     ("Cover", ["Juno Reyes"], [], ["Juno Reyes", "Abe Whitlow"])], rg)
    _derive(album)
    page = _page(album)
    assert page["composers"] == []
    assert [[c["name"] for c in t["composers"]] for t in page["tracks"]] == [[], ["Abe Whitlow"]]


# ─── no credit (Q6) ──────────────────────────────────────────────────────

@pytest.mark.parametrize("tracks, header", [
    ([["Edda Lorn"], ["Edda Lorn"]], "Edda Lorn"),
    ([["Edda Lorn"], ["Edda Lorn"], ["Kip Varo"]], "Edda Lorn"),            # on more than half
    ([["Edda Lorn"], ["Kip Varo"], ["Sal Mire"], ["Edda Lorn"]], "Various Artists"),
])
def test_an_unbound_album_names_its_one_primary_or_the_one_on_most_else_various_artists(node, tracks, header):
    album, _ = node.album("Loose", [(f"t{i}", p, []) for i, p in enumerate(tracks)])
    assert _derive(album) == 0
    page = _page(album)
    assert _header(page) == header
    assert (page["credit"][0]["id"] is None) == (header == "Various Artists")


# ─── events: a rebind, a copy come, the sweep ────────────────────────────

def test_a_rebind_and_a_copy_are_said_and_the_rows_follow_the_current_group(node, scratch_dsn):
    a, b = _gid(), _gid()
    old = node.group("Drift", [("Sel Arno", a, "Sel Arno", "")])
    new = node.group("Drift", [("Sel Arno", a, "Sel Arno", " & "), ("Tam Hollis", b, "Tam Hollis", "")])
    album, _ = node.album("Drift", [("i", ["Sel Arno"], [])], old)
    _derive(album)
    listen = psycopg2.connect(scratch_dsn)
    listen.autocommit = True
    listen.cursor().execute("LISTEN sautium_album_credits")
    try:
        node.cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (new, album))
        node.cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/music/Drift 2')",
                         (album,))
        while len(listen.notifies) < 2 and select.select([listen], [], [], 5) != ([], [], []):
            listen.poll()
        assert [n.payload for n in listen.notifies] == [album, album]
    finally:
        listen.close()
    # until the derive, the readers take no row of another group
    assert _header(_page(album)) == "Sel Arno"
    import credits
    from db_pool import db_query
    due = [r["album_id"] for r in db_query(credits._DUE_SQL)]
    assert due == [album]
    done = credits.derive_album_credits(due)
    # the pages told: the album, and every artist its credit named before or after
    assert done.changed == [album]
    assert done.artists == {node.artist("Sel Arno"), node.artist("Tam Hollis")}
    assert _header(_page(album)) == "Sel Arno & Tam Hollis"
    node.cur.execute("SELECT DISTINCT release_group::text FROM album_credits WHERE album_id = %s", (album,))
    assert node.cur.fetchall() == [(new,)]
    # the album unbound: its rows go
    node.cur.execute("UPDATE albums SET musicbrainz_id = NULL WHERE id = %s", (album,))
    _derive(album)
    assert node.count("album_credits") == 0


def test_a_sweep_keeps_and_a_merge_carries_an_artist_only_a_credit_names(node):
    from canon.identity import repoint_credits
    from sql_queries import ARTIST_UNCREDITED
    a, b = _gid(), _gid()
    rg = node.group("Kept", [("Uma Feld", a, "Uma Feld", " & "), ("Rook Dahl", b, "Rook Dahl", "")])
    album, _ = node.album("Kept", [("i", ["Uma Feld"], [])], rg)
    _derive(album)
    rook = node.artist("Rook Dahl")
    node.cur.execute(f"DELETE FROM artists a WHERE a.id = %s AND {ARTIST_UNCREDITED.format(a='a')}", (rook,))
    assert node.cur.rowcount == 0
    with pytest.raises(psycopg2.errors.RestrictViolation):
        node.cur.execute("DELETE FROM artists WHERE id = %s", (rook,))
    target = node.artist("Rook Dahl Trio")
    import database
    with database.SessionLocal() as db:
        repoint_credits(db, rook, target)
        db.commit()
    node.cur.execute("SELECT artist_id::text FROM album_credits WHERE position = 1")
    assert node.cur.fetchone() == (target,)


# ─── B-292: a merge and a sweep of artists take the derives' lock ────────

def _waits_on_a_lock(node, other: threading.Thread) -> bool:
    """Whether another session of the scratch database waits on a lock (the
    derives' advisory lock, or a row's) — read until one does, or `other`
    ended without waiting (a bounded wait on the database's own state)."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and other.is_alive():
        node.cur.execute("SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                         "AND wait_event_type = 'Lock'")
        if node.cur.fetchone():
            return True
        other.join(0.05)
    return False


def _rook_on_two_rows(node, composers: bool) -> tuple:
    """An owned album whose group credits Uma Feld & Rook Dahl — Rook bound
    by his MBID, on no track — and, with `composers`, its file's tags naming
    him its composer; a second row, "Rook Dahl Trio", the merge's target.
    Returns (album, its track, Rook's MBID, Rook's row, the target's row)."""
    a, b = _gid(), _gid()
    rg = node.group("Held", [("Uma Feld", a, "Uma Feld", " & "), ("Rook Dahl", b, "Rook Dahl", "")])
    album, tids = node.album("Held", [("i", ["Uma Feld"], [])], rg)
    if composers:
        node.cur.execute("UPDATE media_files SET raw_composers = ARRAY['Rook Dahl'] WHERE track_id = %s",
                         (tids[0],))
    return album, tids[0], b, node.artist("Rook Dahl", b, bound=True), node.artist("Rook Dahl Trio")


@pytest.mark.parametrize("derive", ["album credits", "composer credits"])
def test_a_derive_in_a_merges_window_waits_for_it_and_the_merge_completes_first_time(
        node, monkeypatch, derive):
    """The canon merges Rook Dahl into Rook Dahl Trio, and a derive comes
    between its re-point of the credits and its delete of the row it merged
    away, naming that row (by his MBID's binding, or by the name a tag
    writes). Without the derives' lock the derive wrote its credit and the
    merge's delete failed on the RESTRICT key: the merge rolled back to run
    again at the next pass (ALBUM-CREDITS-1 O1). The merge holds the lock
    from its start, so the derive waits for it and comes after: the merge
    completes on its first try, and the derive fails nothing."""
    import credits
    import database
    import canon.identity as identity
    album, track, mbid, rook, trio = _rook_on_two_rows(node, derive == "composer credits")
    derived: list = []

    def derive_now():
        if derive == "album credits":
            derived.append(credits.derive_album_credits([album]))
            return
        with database.SessionLocal() as db:
            credits.derive_composers(db, [track])
            db.commit()
        derived.append(True)

    deriving = threading.Thread(target=derive_now)
    repoint = identity.repoint_credits

    def in_the_window(db, source, target):
        repoint(db, source, target)
        deriving.start()
        _waits_on_a_lock(node, deriving)
    monkeypatch.setattr(identity, "repoint_credits", in_the_window)
    with database.SessionLocal() as db:
        assert identity.recanonicalize_artist(db, rook, "Rook Dahl Trio") == trio
        # the binding goes with the merge, as the canon's callers carry it
        db.execute(sqlalchemy.text("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                                   "VALUES (:m, :a, 'overlap_verified') "
                                   "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id"),
                   {"m": mbid, "a": trio})
        db.commit()
    deriving.join(20)
    assert derived and not deriving.is_alive()
    assert node.count("credits_due") == 0
    if derive == "album credits":
        assert derived[0].failed == []
        node.cur.execute("SELECT artist_id::text FROM album_credits ORDER BY position")
        assert [r[0] for r in node.cur.fetchall()][1] == trio


def test_a_derive_in_a_fold_s_window_writes_no_album_the_fold_removes(node, caplog):
    """The canon folds two rows of one edition into a third in one transaction
    (the editions step, which takes no derives' lock), and the derive of all
    three, read before, comes to its write. Until 2026-12-25 it waited for the
    fold and logged an ERROR of an album that was gone — or the fold's second
    row waited for the derive, and the database ended one of the two."""
    import credits
    import database
    from canon.identity import _update_album_uuid
    rg = node.group("Fold", [("Uma Feld", _gid(), "Uma Feld", "")])
    keeper = node.album("Fold", [("i", ["Uma Feld"], [])], rg)[0]
    rows = sorted(node.album(f"Fold {n}", [("i", ["Uma Feld"], [])], rg)[0] for n in (1, 2))
    derived: list = []
    deriving = threading.Thread(target=lambda: derived.append(credits.derive_album_credits([keeper, *rows])))
    with database.SessionLocal() as db:
        _update_album_uuid(db, rows[1], keeper)
        deriving.start()
        _waits_on_a_lock(node, deriving)
        _update_album_uuid(db, rows[0], keeper)
        db.commit()
    deriving.join(20)
    assert (sorted(derived[0].changed), derived[0].failed) == (sorted([keeper, rows[0]]), [rows[1]])
    # what the worker does with the fold's word: the albums said, and those that failed
    done = credits.derive_album_credits([keeper, *rows])
    assert (done.changed, done.failed) == ([], [])
    node.cur.execute("SELECT album_id::text FROM album_credits")
    assert node.cur.fetchall() == [(keeper,)]
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []


def test_a_derive_holding_a_stubs_credit_keeps_it_from_the_phantom_discard(node, monkeypatch):
    """The phantom canon discards the stubs it could give no MBID, each a row
    nothing names. A derive names one (the album's credit resolves to the
    row holding MusicBrainz's name) and has not committed when the discard
    comes. The discard waits for the derive, then sees its credit: the stub
    stays, and the discard fails nothing. Without the derives' lock it read
    no credit, waited on the stub's row, and its delete failed on the
    RESTRICT key once the derive committed."""
    import contextlib
    import credits
    from canon import phantom
    a, b = _gid(), _gid()
    rg = node.group("Held", [("Uma Feld", a, "Uma Feld", " & "), ("Lone Stub", b, "Lone Stub", "")])
    album, _ = node.album("Held", [("i", ["Uma Feld"], [])], rg)
    stub = node.artist("Lone Stub")
    written, go = threading.Event(), threading.Event()
    real = credits.transaction

    @contextlib.contextmanager
    def held_before_its_commit(cursor_factory=None):
        with real(cursor_factory=cursor_factory) as cur:
            yield cur
            written.set()
            assert go.wait(20)
    monkeypatch.setattr(credits, "transaction", held_before_its_commit)
    derived: list = []
    deriving = threading.Thread(target=lambda: derived.append(credits.derive_album_credits([album])))
    deriving.start()
    assert written.wait(20)
    discarded: list = []

    def discard():
        try:
            discarded.append(phantom._bind_chosen({}, [stub], {}, dry_run=False, discard=True))
        except Exception as e:
            discarded.append(e)
    discarding = threading.Thread(target=discard)
    discarding.start()
    assert _waits_on_a_lock(node, discarding)
    go.set()
    deriving.join(20)
    discarding.join(20)
    assert derived and derived[0].failed == []
    assert discarded and not isinstance(discarded[0], Exception), discarded
    assert discarded[0]["discarded"] == 0
    node.cur.execute("SELECT artist_id::text FROM album_credits ORDER BY position")
    assert [r[0] for r in node.cur.fetchall()] == [node.artist("Uma Feld"), stub]


# ─── rule 6: a node fed by slices asks MusicBrainz ───────────────────────

def test_a_slice_fed_node_asks_musicbrainz_and_the_answer_wakes_the_derive(node, monkeypatch):
    import mb_answers
    a, b = _gid(), _gid()
    node.dump(False)
    # a slice's rows only nominate: their credit is never read
    rg = node.group("Shore", [("Wen Ostra", a, "Wen Ostra", "")])
    album, _ = node.album("Shore", [("i", ["Wen Ostra"], [])], rg)
    woken = []
    monkeypatch.setitem(mb_answers._wakers, "album_credit", woken.extend)
    fake = FakeMusicBrainz().install(monkeypatch)
    fake.artist(a, "Wen Ostra")
    fake.artist(b, "Jory Pell")
    fake.release_group(rg, "Shore", mb_fakes.credit(("Wen Ostra", a, " with "), ("Jory Pell", b)))

    assert _derive(album) == 0
    node.cur.execute("SELECT kind::text, mbid::text FROM mbws_queue")
    assert node.cur.fetchall() == [("release_group", rg)]
    assert _header(_page(album)) == "Wen Ostra"          # the no-credit header meanwhile
    drain()
    assert woken == [album]
    assert _derive(*woken) == 1
    assert _header(_page(album)) == "Wen Ostra with Jory Pell"
    assert ("release_group", rg) in fake.asked and len(fake.asked) == 1
    # an answer kept is not asked again
    assert _derive(album) == 0 and node.count("mbws_queue") == 0


def test_a_node_that_deleted_its_dump_keeps_the_dumps_credit_until_the_answer(node, monkeypatch):
    a, b = _gid(), _gid()
    rg = node.group("Kiln", [("Ash Tove", a, "Ash Tove", " & "), ("Bo Rask", b, "Bo Rask", "")])
    album, _ = node.album("Kiln", [("i", ["Ash Tove"], [])], rg)
    _derive(album)
    node.dump(False)
    FakeMusicBrainz().install(monkeypatch)
    assert _derive(album) == 0
    assert _header(_page(album)) == "Ash Tove & Bo Rask"


def test_a_node_whose_dump_is_gone_with_no_slice_keeps_the_credit_it_read(node, monkeypatch):
    import mb_backend
    a, b = _gid(), _gid()
    rg = node.group("Ember", [("Ash Tove", a, "Ash Tove", " & "), ("Bo Rask", b, "Bo Rask", "")])
    album, _ = node.album("Ember", [("i", ["Ash Tove"], [])], rg)
    _derive(album)
    node.dump(False)
    node.cur.execute("TRUNCATE mb_release_group, mb_artist_credit, mb_artist_credit_name, mb_artist")
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", False)
    assert _derive(album) == 0
    assert _header(_page(album)) == "Ash Tove & Bo Rask"


# ─── a phantom album ─────────────────────────────────────────────────────

def test_a_phantom_album_reads_its_credit_live_and_mints_nobody(node):
    a, b = _gid(), _gid()
    rg = node.group("Unheard", [("Cass Ondre", a, "Cass Ondre", " & "), ("Ny Belo", b, "Ny Belo", "")])
    album, _ = node.album("Unheard", [("i", ["Cass Ondre"], []), ("ii", ["Cass Ondre"], ["Ivy Ross"])],
                          rg, owned=False)
    artists = node.count("artists")
    page = _page(album)
    assert page["is_owned"] is False
    assert _header(page) == "Cass Ondre & Ny Belo"
    assert page["credit"][1]["id"] is None                # no row: text, no tile
    # the header's second name is text: no row is "the header's names"
    assert _lines(page) == ["Cass Ondre", "Cass Ondre feat. Ivy Ross"]
    assert _row(page) == ["Cass Ondre", "Ivy Ross"]
    assert [a["is_owned"] for a in page["artists"]] == [False, False]
    assert node.count("artists") == artists and node.count("album_credits") == 0
