"""What a canon decided on a launcher's database of before 0.3.19 is put right
once its start gives the database its letters (LAUNCHER-LOCALE-1:
db_init.settle_engine, then canon.letters): the canon run blind, given letters
and run again ends where the canon of a database made with letters does.

Under LC_CTYPE C pg_trgm saw only the ASCII of a name, so a misspelt Cyrillic
title was like nothing, and two titles that shared their "(live)" were one."""

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from uuid_utils import album_uuid  # noqa: E402

from desktop import db_init  # noqa: E402
from tests import conftest  # noqa: E402
from tests.mb_fakes import Library, Slice, mbid, slice_fed  # noqa: E402

DB = "sautium_test_canon_letters"
EARLIER = "LOCALE_PROVIDER icu ICU_LOCALE 'und' LOCALE 'C'"

LIVE = [("Группа крови (live)", 285), ("Мама Анархия (live)", 240), ("Спокойная ночь (live)", 370)]
STAR = "Звезда по имени Солнце (live)"
BLOOD = [("Группа крови", 288), ("Закрой за мной дверь", 252), ("Спокойная ночь", 369),
         ("Мама, мы все сошли с ума", 250)]
OTHERS = ("Война", "Легенда", "Бошетунмай", "Дальше действовать", "Попробуй спеть", "Прохожий", "Следи за собой")


# An album MusicBrainz does not know, and one it does: their lengths are near
UNKNOWN = [("Осенний вечер (live)", 180), ("Длинная дорога домой (live)", 200), ("Последний трамвай (live)", 220)]
KNOWN = [("Фабричная сирена (live)", 186), ("Электричка (live)", 194), ("Транквилизатор (live)", 226)]

ALBUMS = [
    ("Дача (live)", UNKNOWN),
    # The file no release holds is at the place of the one it is not, a few seconds off
    ("Концерт", [*LIVE, ("Нигде не изданная (live)", 207), ("Звезда по имени Солнце (live 1988)", 203)]),
    # Another master of the same recordings: other tracks, and each keeps them
    ("Концерт (Remastered)", [(f"{title} [Remastered]", seconds) for title, seconds in LIVE]),
    # Four misspelt tracks of eleven: the residue's
    ("Група крови", [("Група крови", 285), ("Закрой за мной двер", 255), ("Спокойная ноч", 366),
                     ("Мама мы все сошли с ума", 247)]),
    # One more of an album no release holds
    ("Дома", [("Ранняя (demo)", 180)]),
    # Lengths alone, and a misspelt name: the positional pass's
    ("Звизда по имени Солнце", [("Track 11", 210), ("Track 12", 340)])]
GROUPS = [("Концерт", [*LIVE, (STAR, 203)]), ("Кухня", [("Поздняя (demo)", 180)]), ("Завод (live)", KNOWN),
          ("Группа крови", [*BLOOD, *((t, 100 + 7 * i) for i, t in enumerate(OTHERS))]),
          ("Звезда по имени Солнце", [("Песня без слов", 210), ("Печаль", 340)])]


def _library(cur, albums=ALBUMS, groups=GROUPS, artist="Кино", known="Кино", theirs=(), last="") -> None:
    """`albums` are the artist's, an album named again another copy of it;
    `theirs` the known one's own; `last` what is said of it all at the end."""
    for name, held in ((known, theirs), (artist, albums)):
        for n, (title, tracks) in enumerate(held):
            again = title in [other for other, _ in held[:n]]
            Library(cur, name).album(title, tracks, f"/music/{name}/{title}" + "/CD2" * again)
        cur.execute("UPDATE album_variants SET raw_artist = %s WHERE raw_artist IS NULL", (name,))
        cur.execute("UPDATE media_files f SET raw_artist = %s, raw_track_name = t.title FROM tracks t "
                    "WHERE t.id = f.track_id AND f.raw_artist IS NULL", (name,))
    s = Slice(cur)
    credit = s.credit((s.artist(mbid(), known), known))
    for title, tracks in groups:
        s.release(mbid(), title, s.release_group(mbid(), title, credit), credit,
                  [(t, seconds * 1000, mbid()) for t, seconds in tracks])
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"x\"')")
    if last:
        cur.execute(last)


def _together(cur, artist, tracks, credited, songs=None) -> None:
    """The artist's album, each of its tracks credited as `credited` says:
    MusicBrainz's artists, with an alias or none. `songs`: his own, where they
    are others."""
    Library(cur, artist).album("Вместе", songs or [(t, seconds) for t, seconds, _by in tracks])
    s, mb = Slice(cur), {}
    for name, alias in credited.items():
        mb[name] = s.artist(mbid(), name, aliases=[alias] if alias else [])
    every = s.credit(*((mb[name], name) for name in credited))
    by = {names: s.credit(*((mb[name], name) for name in names)) for _t, _s, names in tracks}
    s.release(mbid(), "Вместе", s.release_group(mbid(), "Вместе", every), every,
              [(t, seconds * 1000, mbid(), by[names]) for t, seconds, names in tracks])
    cur.execute("UPDATE album_variants SET raw_artist = %s", (artist,))
    cur.execute("UPDATE media_files f SET raw_artist = %s, raw_track_name = t.title FROM tracks t "
                "WHERE t.id = f.track_id", (artist,))
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"x\"')")


def _write(dsn: str, sql: str) -> int:
    conn = psycopg2.connect(dsn)
    with conn, conn.cursor() as cur:
        cur.execute(sql)
        n = cur.rowcount
    conn.close()
    return n


def _passes(every: bool = True) -> None:
    """The canon until nothing changes: over every artist as a full scan asks
    them, or over those due alone, as a trigger does."""
    import db_pool
    from canon.content import canonicalize_pending, distill_album_residue
    for _ in range(4):
        if every:
            with db_pool.get_conn() as conn, conn.cursor() as cur:
                cur.execute("UPDATE artists SET last_mb_sync = NULL")
        assert canonicalize_pending()["errors"] == 0
        assert distill_album_residue(dry_run=False)["failed"] == 0


def _decided(dsn: str) -> dict:
    """{file: its artist, its recording, whether that recording's binding
    names its track, its album's group and title}."""
    conn = psycopg2.connect(dsn)
    with conn.cursor() as cur:
        cur.execute("""SELECT f.file_path, ar.name, r.name, tm.track_id = f.track_id, g.name, al.title
                         FROM media_files f
                         JOIN album_variants av ON av.id = f.album_variant_id JOIN albums al ON al.id = av.album_id
                         JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                         JOIN artists ar ON ar.id = ta.artist_id
                         LEFT JOIN mb_recording r ON r.gid = f.recording_mbid
                         LEFT JOIN track_mbids tm ON tm.recording_mbid = f.recording_mbid
                         LEFT JOIN mb_release_group g ON g.gid = al.musicbrainz_id""")
        got = {path: tuple(rest) for path, *rest in cur.fetchall()}
    conn.close()
    return got


class Node:
    """A node's database and the backend's sessions on it."""

    def __init__(self, admin, monkeypatch):
        self.admin, self.monkeypatch, self.closers = admin, monkeypatch, []
        self.dsn = "postgresql://{user}:{password}@{host}:{port}/".format(**conftest.PG) + DB

    def stop(self) -> None:
        while self.closers:
            self.closers.pop()()

    def drop(self) -> None:
        self.stop()
        self.admin.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")

    def make(self, locale: str, fill=_library, **library) -> dict:
        """The database made under `locale`, the library and the canon's
        passes over it: what they decided."""
        self.drop()
        self.admin.execute(f"CREATE DATABASE {DB} TEMPLATE template0 ENCODING UTF8 {locale}")
        conn = psycopg2.connect(self.dsn)
        db_init.apply_migrations(conn)
        conn.commit()
        conn.close()
        conn, pool, engine = slice_fed(self.dsn, self.monkeypatch)
        self.closers += [pool.closeall, engine.dispose, conn.close]
        with conn.cursor() as cur:
            fill(cur, **library)
        _passes()
        return _decided(self.dsn)

    def give_letters(self) -> None:
        """The launcher's start, then a backend of new sessions."""
        import canon.content
        import database
        import db_pool
        from psycopg2.pool import ThreadedConnectionPool
        from sqlalchemy.orm import sessionmaker
        self.stop()
        real = psycopg2.connect
        with self.monkeypatch.context() as m:
            m.setattr(db_init.psycopg2, "connect", lambda **_k: real(self.dsn))
            assert db_init.settle_engine("unused") is None
        pool, engine = ThreadedConnectionPool(1, 8, dsn=self.dsn), database.make_engine(self.dsn)
        self.closers += [pool.closeall, engine.dispose]
        self.monkeypatch.setattr(db_pool, "_pool", pool)
        for module in (database, canon.content):
            self.monkeypatch.setattr(module, "SessionLocal", sessionmaker(bind=engine))

    def make_right(self, **library) -> dict:
        return self.make(db_init.launcher_locale(self.admin).as_string(self.admin), **library)


@pytest.fixture
def node(monkeypatch):
    conn = conftest._admin()
    if conn is None:
        pytest.skip("no PostgreSQL for a scratch database")
    with conn.cursor() as cur:
        cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if not cur.fetchone()[0]:
            pytest.skip("the step is a superuser's")
        made = Node(cur, monkeypatch)
        yield made
        made.drop()
    conn.close()


def _signable(dsn: str) -> set:
    conn = psycopg2.connect(dsn)
    with conn.cursor() as cur:
        cur.execute("SELECT recording_mbid::text, track_id::text, matcher_version FROM track_mbids WHERE NOT imported")
        got = set(cur.fetchall())
    conn.close()
    return got


def _artists(dsn: str) -> set:
    """Each owned artist's MBID, and each album's of its credits, by
    MusicBrainz's name for it."""
    conn = psycopg2.connect(dsn)
    with conn.cursor() as cur:
        cur.execute("""SELECT DISTINCT NULL, a.name, m.name FROM artists a JOIN track_artists ta ON ta.artist_id = a.id
                         JOIN owned_files f ON f.track_id = ta.track_id
                         LEFT JOIN artist_mbids am ON am.artist_id = a.id LEFT JOIN mb_artist m ON m.gid = am.mbid
                       UNION SELECT al.title, a.name, m.name FROM album_artists aa JOIN albums al ON al.id = aa.album_id
                         JOIN artists a ON a.id = aa.artist_id LEFT JOIN mb_artist m ON m.gid = aa.mbid
                        WHERE EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)""")
        got = set(cur.fetchall())
    conn.close()
    return got


def test_a_canon_run_blind_and_again_with_letters_ends_where_one_with_letters_does(node):
    from canon import letters
    right = node.make_right()
    blind = node.make(EARLIER)
    # It was wrong each way: bound to a song it is not, named after an album
    # it is not, and left out
    assert blind["/music/Кино/Концерт/04.flac"] != right["/music/Кино/Концерт/04.flac"]
    assert blind["/music/Кино/Дома/01.flac"][1] == "Поздняя (demo)"
    assert {tuple(blind[f"/music/Кино/Дача (live)/{n:02d}.flac"][3:]) for n in (1, 2, 3)} == {("Завод (live)",) * 2}
    assert right["/music/Кино/Дача (live)/01.flac"] == ("Кино", None, None, None, "Дача (live)")
    assert {k for k, v in right.items() if v[3] and not blind[k][3]} == {
        f"/music/Кино/{album}/{n:02d}.flac" for album, files in (("Група крови", 4), ("Звизда по имени Солнце", 2))
        for n in range(1, files + 1)}
    node.give_letters()
    letters.run()
    _passes(every=False)
    _passes()       # an album the residue bound takes its group's name at its artist's next pass
    assert _decided(node.dsn) == right


NOWHERE = ("Нигде (live)", 285)
ANTHOLOGY = [UNKNOWN[0], ("Aaa", 411), ("Bbb", 533)]
SUMMER = ("Летний (remix)", [("Осень (remix)", 180), ("Берег (remix)", 200), ("Пожар (remix)", 220)])
WINTER = ("Зимний (remix)", [("Снег (remix)", 181), ("Облако (remix)", 201), ("Дорога (remix)", 219)])
KITCHEN = ("Кухня", [("Поздняя (remix)", 180), ("Гость", 300), ("Тень", 320)])
DJS = dict(artist="DJ Смеш", known="DJ Грув")


class Anyone:
    def __contains__(self, _mbid) -> bool:
        return True


@pytest.mark.parametrize("library", [
    # two unknown albums were bound to one group, and a recording has one row
    dict(albums=[ALBUMS[1], ("Дача (live)", UNKNOWN), ("Причал (live)", [
        ("Утренний туман (live)", 181), ("Старый причал (live)", 201), ("Белая ворона (live)", 221)])]),
    # the album it was taken for is owned too: both were copies of one
    dict(albums=[ALBUMS[1], ("Завод (live)", KNOWN), ("Дача (live)", UNKNOWN)]),
    dict(albums=[ALBUMS[1], ("Дача (live)", UNKNOWN), ("Завод (live)", KNOWN)]),
    # one song too many in the right album, named as another is, before it and after
    dict(albums=[("Концерт", [NOWHERE, *LIVE])], groups=[("Концерт", LIVE)]),
    dict(albums=[("Концерт", [*LIVE, NOWHERE])], groups=[("Концерт", LIVE)]),
    # as long as the song it is not, but at another's place
    dict(albums=[("Концерт", [("Нигде (live)", 203), *LIVE])], groups=[("Концерт", [*LIVE, (STAR, 203)])]),
    # a song of the unknown album stands on an anthology the positional pass bound
    dict(albums=[ALBUMS[1], ("Дача (live)", UNKNOWN), ("Сборник", ANTHOLOGY)],
         groups=[*GROUPS, ("Антология", [("Первая", 180), ("Вторая", 411), ("Третья", 533)])]),
    # the artist himself is another
    dict(albums=[SUMMER], groups=[("Зимний (remix)", [("Снег (remix)", 186), ("Облако (remix)", 206),
                                                      ("Дорога (remix)", 214)])], **DJS),
    dict(albums=[SUMMER], groups=[WINTER], **DJS),
    # … and has a song of that title too, on an album or alone under the very name
    dict(albums=[SUMMER], groups=[(WINTER[0], [("Осень (remix)", 181), *WINTER[1][1:]])], **DJS),
    dict(albums=[("Осень", [("Осень", 180)])], groups=[("Осень", [("Осень", 181)])], **DJS),
    # … by a sampler, which is credited to others
    dict(albums=[SUMMER], groups=[(WINTER[0], [("Осень (remix)", 181), *WINTER[1][1:]])], **DJS, last="""
        INSERT INTO mb_artist_credit (id, name, artist_count) VALUES (999999, 'Various Artists', 1);
        UPDATE mb_release_group SET artist_credit = 999999"""),
    # … whom the owner has as well: an MBID stands on one artist alone
    dict(albums=[SUMMER], groups=[WINTER], theirs=[WINTER], **DJS),
    dict(albums=[("Дома", [("Ранняя (remix)", 180)])], groups=[KITCHEN], theirs=[KITCHEN], **DJS),
    # … as a loose track
    dict(albums=[("#loose", [("Осень", 180)])], groups=[("Осень", [("Осень", 181)])],
         theirs=[("Осень", [("Осень", 181)])], last="UPDATE albums SET loose = TRUE WHERE title = '#loose'", **DJS),
    # one the search finds with letters too, by content that is not his
    dict(albums=[SUMMER], groups=[WINTER], artist="DJ Грув Master", known="DJ Грув"),
    # alike enough for songs of one length, which theirs, on the recordings alone, are not
    dict(albums=[("Сезоны (live)", [("Последняя осень (live)", 180), ("Первый снег (live)", 200),
                                    ("Старая песня (live)", 220)])],
         groups=[("Города (live)", [("Последняя весна (live)", 300), ("Первый дождь (live)", 330),
                                    ("Новая песня (live)", 360)])], last="UPDATE mb_track SET length = NULL"),
], ids=["two-of-one-group", "the-right-one-first", "the-right-one-second", "one-too-many-first",
        "one-too-many-last", "at-anothers-place", "on-an-anthology", "another-artist", "another-artist-to-the-second",
        "another-artist-one-title", "another-artist-one-song", "on-a-sampler", "both-artists", "both-artists-one-song",
        "both-artists-loose", "a-guess", "of-another-length"])
def test_nothing_it_mistook_stays(node, monkeypatch, library):
    from canon import content, letters
    right = node.make_right(**library)
    names = _artists(node.dsn)
    with monkeypatch.context() as m:
        # the matcher of those nodes took a one-track album's lone hit for anyone's,
        # whoever the search found for the artist, and a title at any length,
        # for the recording and for the group
        m.setattr(content, "_his_mbids", lambda _name, resolved: Anyone())
        m.setattr(content, "bearers", lambda _name, of: set(of))
        m.setattr(content, "_STAMP_TOL", content._NO_DUR)
        m.setattr(content, "_STAMP_FTOL", content._NO_DUR)
        assert content._RG_BY_LENGTHS in content._RG_SQL
        m.setattr(content, "_RG_SQL", content._RG_SQL.replace(content._RG_BY_LENGTHS, "TRUE"))
        assert node.make(EARLIER, **library) != right
    node.give_letters()
    letters.run()
    _passes(every=False)
    assert _decided(node.dsn) == right and _artists(node.dsn) == names


def test_a_track_of_two_artists_speaks_for_the_one_it_is_by(node):
    """Its recording stays, the other's wrong MBID does not, though the tag
    names both."""
    from canon import letters
    node.make(EARLIER, albums=[SUMMER], groups=[WINTER], theirs=[WINTER], **DJS, last="""
        INSERT INTO track_artists (track_id, artist_id, role)
        SELECT t.id, a.id, 'primary' FROM tracks t, artists a WHERE t.title = 'Снег (remix)' AND a.name = 'DJ Смеш';
        UPDATE media_files SET raw_artist = 'DJ Грув feat. DJ Смеш' WHERE raw_track_name = 'Снег (remix)'""")
    assert (WINTER[0], "DJ Смеш", "DJ Грув") in _artists(node.dsn)
    node.give_letters()
    letters.run()
    now = _decided(node.dsn)
    assert now["/music/DJ Грув/Зимний (remix)/01.flac"][1] == "Снег (remix)"
    assert now["/music/DJ Смеш/Летний (remix)/01.flac"][1] is None
    assert {n for n in _artists(node.dsn) if n[1] == "DJ Смеш" and n[2]} == set()


@pytest.mark.parametrize("lost, group, right, said", [
    ("recordings_dropped", "Live", [("Encore", 240)], "SELECT 1"),
    ("albums_renamed", "Гастроли по стране (live)", [], "UPDATE media_files SET recording_mbid = NULL"),
], ids=["a-recording", "a-group"])
def test_an_artist_of_no_such_letter_is_due_where_he_lost_something(node, lost, group, right, said):
    from canon import letters
    blind = node.make(EARLIER, artist="Band", known="Band",
                      albums=[("Live", [("Live", 180), ("Demo", 200), ("Remix", 220), *right])],
                      groups=[(group, [
                          ("Прогулка у моря (live)", 185), ("Старый причал (demo)", 205),
                          ("Белая ворона (remix)", 225), *right])])
    assert all(v[1] and v[3] for v in blind.values()), blind
    _write(node.dsn, said + "; UPDATE artists SET last_mb_sync = now()")
    node.give_letters()
    st = letters.run()
    assert [k for k in ("recordings_dropped", "albums_renamed") if st[k]] == [lost]
    assert _write(node.dsn, "SELECT 1 FROM artists WHERE last_mb_sync IS NULL") == 1


def test_an_artist_whose_files_are_gone_keeps_what_they_said(node):
    from canon import letters
    node.make_right(albums=[WINTER], groups=[WINTER], artist="DJ Грув Master", known="DJ Грув")
    _write(node.dsn, "DELETE FROM media_files; UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL")
    letters.run()
    assert _write(node.dsn, "SELECT 1 FROM artist_mbids") == 1


class Killed(BaseException):
    """The process ends here."""


def test_a_step_cut_anywhere_is_finished_by_the_next(node, monkeypatch):
    import database
    from canon import album_titles, letters
    library = dict(albums=[*ALBUMS, ("Завод (live)", KNOWN)])
    right = node.make_right(**library)
    opened = database.get_db_context
    for n in range(1, 50):
        node.make(EARLIER, **library)
        node.give_letters()
        count = []

        def cut():
            count.append(1)
            if len(count) == n:
                raise Killed(n)
            return opened()
        with monkeypatch.context() as m:
            for module in (letters, album_titles):
                m.setattr(module, "get_db_context", cut)
            try:
                letters.run()
                break
            except Killed:
                pass
        letters.run()
        _passes(every=False)
        # by whom it woke alone: a title alone waits for its artist's next pass
        assert {f: v[:4] for f, v in _decided(node.dsn).items()} == {f: v[:4] for f, v in right.items()}, n
        _passes()
        assert _decided(node.dsn) == right, n
    assert n > 3


def test_a_recording_musicbrainz_merged_since_is_found_by_its_old_mbid(node):
    from canon import letters
    right = node.make_right(albums=[ALBUMS[1], ("Дача (live)", UNKNOWN)])
    node.make(EARLIER, albums=[ALBUMS[1], ("Дача (live)", UNKNOWN)])
    assert _write(node.dsn, """
        WITH old AS (SELECT id, gid FROM mb_recording WHERE gid IN (
                         SELECT recording_mbid FROM media_files WHERE file_path LIKE '%/Дача (live)/%')),
             kept AS (INSERT INTO mb_recording_gid_redirect (gid, new_id) SELECT gid, id FROM old)
        UPDATE mb_recording r SET gid = gen_random_uuid() FROM old WHERE old.id = r.id""") == len(UNKNOWN)
    node.give_letters()
    letters.run()
    _passes(every=False)
    assert _decided(node.dsn) == right


def test_an_hqplayers_own_copy_is_read_too(node):
    from canon import letters
    node.make(EARLIER, albums=[ALBUMS[1], ("Дача (live)", UNKNOWN)])
    _write(node.dsn, """
        INSERT INTO hqp_endpoints (name) VALUES ('box');
        UPDATE album_variants SET location = 'hqplayer', hqp_endpoint_id = (SELECT id FROM hqp_endpoints)
         WHERE raw_title = 'Дача (live)';
        INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path, duration_seconds, track_number, disc_number,
                                       raw_track_name, raw_artist, raw_album, recording_mbid)
        SELECT track_id, album_variant_id, file_path, duration_seconds, track_number, disc_number,
               raw_track_name, raw_artist, 'Дача (live)', recording_mbid FROM media_files WHERE file_path LIKE '%/Дача (live)/%';
        DELETE FROM media_files WHERE file_path LIKE '%/Дача (live)/%'""")
    theirs = "SELECT 1 FROM hqp_library_files f JOIN album_variants av ON av.id = f.album_variant_id " \
             "JOIN albums al ON al.id = av.album_id WHERE "
    assert _write(node.dsn, theirs + "f.recording_mbid IS NOT NULL AND al.title = 'Завод (live)'") == len(UNKNOWN)
    node.give_letters()
    letters.run()
    assert _write(node.dsn, theirs + "f.recording_mbid IS NULL AND al.title = 'Дача (live)'") == len(UNKNOWN)


MILES, TRANE = ("Miles Davis", "John Coltrane")
SMASH, GROOVE = ("DJ Смеш", "DJ Грув")
OWN_NAME = "UPDATE mb_artist SET name = 'Smash' WHERE name = 'DJ Смеш'"


@pytest.mark.parametrize("artist, credited, solo, said", [
    # a row of two, misspelt: its members hold the MBIDs, and one has a name in other letters
    ("Miles Davis & Jon Coltrane", {MILES: "マイルス", TRANE: None}, None, None),
    ("DJ Смеш & DJ Груув", {SMASH: None, GROOVE: None}, None, None),
    # him and another on one song, him alone on the rest; and whoever said who he is
    (SMASH, {SMASH: None, GROOVE: None}, SMASH, None),
    (SMASH, {SMASH: None, GROOVE: None}, None, "UPDATE artist_mbids SET confidence = 'user'"),
    (SMASH, {SMASH: None, GROOVE: None}, None, "DELETE FROM artist_mbids; UPDATE album_artists SET mbid = NULL"),
    (SMASH, {SMASH: None, GROOVE: None}, None, OWN_NAME + "; UPDATE artist_mbids SET confidence = 'user'; "
                                                          "UPDATE album_artists SET mbid = NULL"),
    (SMASH, {SMASH: None, GROOVE: None}, None, OWN_NAME + "; DELETE FROM artist_mbids"),
], ids=["compound", "compound-in-cyrillic", "with-another-once", "a-person's", "by-name", "a-person's-other-name",
        "by-an-album's-credit"])
def test_a_song_of_several_speaks_for_each_of_them(node, artist, credited, solo, said):
    """A name alike to one of a recording's artists by its ASCII alone takes
    nothing from a file that is another's of them."""
    from canon import letters
    both = tuple(credited)
    rest = (solo,) if solo else both
    node.make_right(fill=_together, artist=artist, credited=credited,
                    tracks=[("Осень", 180, both), ("Берег", 200, rest), ("Пожар", 220, rest)])
    if said:
        _write(node.dsn, said)
    before = _decided(node.dsn)
    assert [v[1] is not None and v[3] for v in before.values()] == ["Вместе"] * 3
    st = letters.run()
    assert (st["recordings_dropped"], st["albums_renamed"]) == (0, 0)
    assert _decided(node.dsn) == before


def test_a_row_of_many_is_known_by_the_names_it_holds(node):
    from canon import letters
    names = ("DJ Смеш", "Винтаж", "Градусы", "Потап")
    before = node.make(EARLIER, fill=_together, artist="DJ Смеш & Винтаж & Градуси & Потап",
                       credited=dict.fromkeys(names),
                       tracks=[("Осень", 180, names), ("Берег", 200, names), ("Пожар", 220, names)])
    assert [v[1] is not None and v[3] for v in before.values()] == ["Вместе"] * 3
    node.give_letters()
    letters.run()
    assert _decided(node.dsn) == before


def test_a_pair_taken_for_another_is_remembered_over_a_cut(node, monkeypatch):
    """One title in common; the row of two holds no MBID, so the recordings
    were all that told whom it had been taken for."""
    from canon import letters
    others, theirs = (GROOVE, "DJ Рыба"), [("Осень (remix)", 181), *WINTER[1][1:]]
    ends = []
    for cut in (False, True):
        node.make(EARLIER, fill=_together, artist="DJ Смеш & DJ Ким", credited=dict.fromkeys(others),
                  tracks=[(t, seconds, others) for t, seconds in theirs], songs=SUMMER[1])
        node.give_letters()
        if cut:
            with monkeypatch.context() as m:
                m.setattr(letters, "_false_groups", lambda *_a: (_ for _ in ()).throw(Killed()))
                with pytest.raises(Killed):
                    letters.run()
        letters.run()
        ends.append(_decided(node.dsn))
        assert _write(node.dsn, "SELECT 1 FROM user_settings WHERE key = 'canon.letters_pairs'") == 0
    assert ends[0] == ends[1] and {v[1:4] for v in ends[0].values()} == {(None, None, None)}


def test_another_artist_of_a_wrong_song_does_not_vouch_for_it(node):
    """Кино is on it by the tag, and rightly bound elsewhere, but no name on
    the recording is his. That recording alone says who it was taken for: an
    MBID stands on one artist's row, and not on his."""
    from canon import letters
    song = (WINTER[0], [("Осень (remix)", 181), ("Берег (remix)", 201), ("Пожар (remix)", 219)])
    node.make(EARLIER, albums=[SUMMER], groups=[song], **DJS)
    assert {v[1] for v in _decided(node.dsn).values()} == {t for t, _ in song[1]}
    _write(node.dsn, """
        DELETE FROM artist_mbids; UPDATE album_artists SET mbid = NULL;
        INSERT INTO artists (id, name) VALUES (gen_random_uuid(), 'Кино');
        INSERT INTO mb_artist (id, gid, name, sort_name) VALUES (1, gen_random_uuid(), 'Кино', 'Кино');
        INSERT INTO mb_artist_credit (id, name, artist_count) VALUES (1, 'Кино', 1);
        INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name, join_phrase) VALUES (1, 0, 1, 'Кино', '');
        INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (1, gen_random_uuid(), 'Война', 1, 245000);
        INSERT INTO artist_mbids (mbid, artist_id, confidence)
        SELECT m.gid, a.id, 'overlap_verified' FROM mb_artist m, artists a WHERE m.name = 'Кино' AND a.name = 'Кино';
        INSERT INTO track_artists (track_id, artist_id, role)
        SELECT f.track_id, a.id, 'primary' FROM media_files f, artists a WHERE a.name = 'Кино'""")
    node.give_letters()
    letters.run()
    assert _write(node.dsn, "SELECT 1 FROM media_files WHERE recording_mbid IS NULL") == 3


def test_the_folder_rule_has_the_last_word_on_a_copy_that_leaves(node):
    """One the canon had lifted out of an artist's loose tracks is one of them
    again at its folder's next re-read, which no other folder is asked for."""
    from canon import letters
    node.make(EARLIER, albums=[ALBUMS[1], ("Дача (live)", UNKNOWN)])
    _write(node.dsn, "UPDATE media_files SET tags_read_rev = 1; "
                     "INSERT INTO library_folders (path, tags_read_rev) VALUES ('/a', 1), ('/b', 1)")
    node.give_letters()
    letters.run()
    assert _write(node.dsn, "SELECT 1 FROM media_files WHERE tags_read_rev = 0") == len(UNKNOWN)
    assert _write(node.dsn, "SELECT 1 FROM media_files WHERE tags_read_rev = 0 "
                            "AND file_path LIKE '%/Дача (live)/%'") == len(UNKNOWN)
    # and the start asks for it (scanner.reread_due)
    assert _write(node.dsn, "SELECT 1 FROM library_folders WHERE tags_read_rev IS NULL") == 2


ENGLISH = dict(albums=[("Songs", [("Aaa", 180), ("Bbb", 200), ("Ccc", 220)])],
               groups=[("Songs", [("Aaa", 180), ("Bbb", 200), ("Ccc", 220)])], artist="Band", known="Band")
BLIND = dict(albums=[ALBUMS[1], ("Дача (live)", UNKNOWN)])


MISTAKEN_ONE = """
        INSERT INTO artists (id, name) VALUES (gen_random_uuid(), 'DJ Смеш');
        INSERT INTO mb_artist (id, gid, name, sort_name) VALUES (1, gen_random_uuid(), 'DJ Грув', 'DJ Грув');
        INSERT INTO mb_artist_credit (id, name, artist_count) VALUES (1, 'DJ Грув', 1);
        INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name, join_phrase)
        VALUES (1, 0, 1, 'DJ Грув', '');
        INSERT INTO artist_mbids (mbid, artist_id, confidence)
        SELECT m.gid, a.id, 'overlap_verified' FROM mb_artist m, artists a WHERE m.id = 1 AND a.name = 'DJ Смеш';
        INSERT INTO track_artists (track_id, artist_id, role)
        SELECT t.id, a.id, 'primary' FROM tracks t, artists a
         WHERE t.title = 'Группа крови (live)' AND a.name = 'DJ Смеш';
        UPDATE media_files SET recording_mbid = NULL"""


@pytest.mark.parametrize("library, said, stays", [
    # another tier, a person, another author or the seed said it
    (BLIND, "UPDATE album_variants SET positional_bound = TRUE", "recording"),
    (BLIND, "UPDATE track_mbids SET imported = TRUE", "recording"),
    (BLIND, "UPDATE track_mbids SET confidence = 'positional'", "recording"),
    (BLIND, "UPDATE track_mbids SET confidence = 'user'", "recording"),
    (BLIND, "UPDATE album_variants SET positional_bound = TRUE; UPDATE media_files SET recording_mbid = NULL", "group"),
    (BLIND, "UPDATE albums SET mb_match_confidence = 'ai'", "group"),
    (BLIND, "UPDATE albums SET mb_match_confidence = 'user'", "group"),
    (BLIND, "UPDATE albums SET imported = TRUE", "group"),
    (BLIND, "INSERT INTO seed_picks (album_id, tier, rank) SELECT id, 1, row_number() OVER () FROM albums", "group"),
    (dict(albums=[SUMMER], groups=[WINTER], **DJS), "UPDATE artist_mbids SET confidence = 'user'", "artist"),
    (dict(albums=[SUMMER], groups=[(WINTER[0], SUMMER[1])], **DJS), "UPDATE artist_mbids SET confidence = 'user'",
     "recording"),
    # his name alone says it, and nothing of his now
    (dict(albums=[WINTER], groups=[WINTER], artist="DJ Аквариумист Большой", known="DJ Аквариумист Болшой"),
     "UPDATE media_files SET recording_mbid = NULL; UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL",
     "artist"),
    # MusicBrainz calls him otherwise since, and never was he found by half a name
    (dict(albums=[("Концерт", LIVE)], groups=[("Концерт", LIVE)]), "UPDATE mb_artist SET name = 'Аквариум'", "recording"),
    # his name holds the other, or is in it
    (dict(albums=[WINTER], groups=[WINTER], artist="DJ Смеш, Преображенский Владимир", known="DJ Смеш"),
     "SELECT 1", "recording"),
    (dict(albums=[WINTER], groups=[WINTER], artist="DJ Смеш", known="DJ Смеш & Владимир Преображенский"),
     "SELECT 1", "recording"),
    # one song of the copy is by a wrongly named one: the copy is another's,
    # and is his with nobody's MBID, but the group is not that one's
    (dict(albums=[("Концерт", LIVE)], groups=[("Концерт", LIVE)]), MISTAKEN_ONE + """;
        UPDATE mb_track SET artist_credit = 1 WHERE name = 'Группа крови (live)'""", "group"),
    (dict(albums=[("Концерт", LIVE)], groups=[("Концерт", LIVE)]), MISTAKEN_ONE + """;
        DELETE FROM artist_mbids WHERE artist_id <> (SELECT id FROM artists WHERE name = 'DJ Смеш');
        UPDATE album_artists SET mbid = NULL""", "group"),
    # the node holds no track of the group to say otherwise
    (BLIND, "DELETE FROM mb_track", "group"),
    # no letter was unseen: MusicBrainz's row has changed since
    (ENGLISH, "UPDATE mb_recording SET name = 'Xyz'; UPDATE mb_track SET name = 'Xyz'", "recording"),
], ids=["positional", "imported", "by-positions", "a-person's", "positional-group", "ai-group", "a-person's-group",
        "imported-group", "seed", "a-person's-artist", "a-person's-artist's-songs", "by-his-name", "called-otherwise",
        "holds-the-other", "is-in-the-other", "another-of-the-copy", "not-that-one's-group",
        "no-tracks", "seen-by-anyone"])
def test_what_blindness_does_not_explain_is_not_weighed(node, library, said, stays):
    from canon import letters
    node.make(EARLIER, **library)
    _write(node.dsn, said)
    before, names = _decided(node.dsn), _artists(node.dsn)
    node.give_letters()
    letters.run()
    now = _decided(node.dsn)
    if stays == "recording":
        assert sum(v[1] is not None for v in before.values()) >= len(before) - 2
        # of two files of one recording the one whose track does not hold its
        # binding is spoken for by its copy alone
        said_of = {f for f, v in before.items() if v[2] or "album_variants" in said}
        assert {f: v for f, v in now.items() if f in said_of} == {f: before[f] for f in said_of}
        assert len(said_of) >= len(before) - 1 and _artists(node.dsn) == names
    elif stays == "group":
        assert {f: v[3:] for f, v in now.items()} == {f: v[3:] for f, v in before.items()}
        assert all(v[3] for v in before.values())
    else:
        his = {n for n in names if n[0] is None}
        assert [n[2] for n in his] == [library["known"]] and his <= _artists(node.dsn)


def test_a_binding_another_author_gave_another_track_stays(node):
    from canon import letters
    node.make(EARLIER, **BLIND)
    theirs = "UPDATE track_mbids SET imported = TRUE, track_id = (SELECT id FROM tracks WHERE title = 'Мама Анархия (live)') " \
             "WHERE recording_mbid IN (SELECT recording_mbid FROM media_files WHERE file_path LIKE '%/Дача (live)/%')"
    assert _write(node.dsn, theirs) == len(UNKNOWN)
    node.give_letters()
    letters.run()
    assert _write(node.dsn, "SELECT 1 FROM track_mbids WHERE imported") == len(UNKNOWN)
    assert _decided(node.dsn)["/music/Кино/Дача (live)/01.flac"][1] is None


TRAIN = ("Полночный экспресс", 233)
WALK = ("Закрой за мной дверь", 252)
NO_LENGTH = "UPDATE mb_track SET length = NULL WHERE name = 'Полночный экспресс'"


@pytest.mark.parametrize("library, bound", [
    (dict(albums=[*ALBUMS, ("Вечер в Лужниках", LIVE)], last=None), 0),
    # an MBID his recordings alone say, and a group no recording of the album
    # says but its tracks do
    (dict(albums=[*ALBUMS, ("Вечер в Лужниках", LIVE)], artist="Группа Кино", last=None), 0),
    # a second disc of nothing MusicBrainz has, under a title it spells otherwise
    (dict(albums=[("Група крови", BLOOD), ("Група крови", [("Разговор в студии", 95), ("Репетиция дома", 133)])],
          groups=[("Группа крови", BLOOD)]), 4),
    # a misspelt song MusicBrainz has no length for, on the track or at all
    (dict(albums=[("Группа крови", [*BLOOD, ("Полночний експресс", 233)])], groups=[("Группа крови", [*BLOOD, TRAIN])],
          last=NO_LENGTH), 5),
    (dict(albums=[("Группа крови", [*BLOOD, ("Полночний експресс", 233)])], groups=[("Группа крови", [*BLOOD, TRAIN])],
          last=NO_LENGTH + "; UPDATE mb_recording SET length = NULL WHERE name = 'Полночный экспресс'"), 5),
    # a long misspelt one, near by its share alone: the residue's
    (dict(albums=[("Группа крови", BLOOD), ("Дальний кассмос", [("Дорога к далёким звездам", 1200)])],
          groups=[("Группа крови", BLOOD), ("Дальний космос", [("Дорога к далёким звёздам", 1218)])]), 4),
    # a title that holds the other whole, and one alike at any length
    (dict(albums=[("Группа крови", [*BLOOD, (WALK[0] + ", запись на репетиции в Ленинграде", 252)])],
          groups=[("Группа крови", BLOOD)]), 5),
    (dict(albums=[("Группа крови", [("Група крови", 388), ("Закрой за мной двер", 352), ("Спокойная ноч", 469)])],
          groups=[("Группа крови", BLOOD)]), 3),
    # an artist the search finds, though nothing else says he is one
    (dict(albums=[WINTER], groups=[WINTER], artist="DJ Грув Master", known="DJ Грув"), 3),
    # … and one by the encoding his tag was garbled in
    (dict(albums=[WINTER], groups=[WINTER], artist="Áè-2", known="Би-2"), 3),
    # a song of its own, but for what the tag says of the mix
    (dict(albums=[("#loose", [("Война (Original Mix)", 107)])], groups=[("Группа крови", [*BLOOD, ("Война", 107)])],
          last="UPDATE albums SET loose = TRUE"), 1),
], ids=["library", "by-recordings-alone", "bonus-disc", "no-track-length", "no-length", "long", "contained", "title-alone",
        "found-by-search", "found-by-a-probe", "mix"])
def test_what_a_canon_with_letters_decided_stands_untouched_and_signed(node, monkeypatch, library, bound):
    """Nothing right waits for a pass, or for MusicBrainz, to be said again."""
    from canon import content, letters
    # a title was enough at any length until 2026-12-25
    monkeypatch.setattr(content, "_STAMP_TOL", content._NO_DUR)
    monkeypatch.setattr(content, "_STAMP_FTOL", content._NO_DUR)
    whole = library.get("last", "") is None
    node.make_right(**{k: v for k, v in library.items() if v is not None})
    if whole:
        assert _write(node.dsn, "UPDATE media_files SET recording_mbid = NULL "
                                "WHERE file_path LIKE '%/Вечер в Лужниках/%'") == len(LIVE)
    before, names, signed = _decided(node.dsn), _artists(node.dsn), _signable(node.dsn)
    if whole:
        path, = (f for f in before if f.endswith("/Вечер в Лужниках/01.flac"))
        assert before[path][3] == "Концерт" and any(n[0] == "Концерт" and n[2] == "Кино" for n in names)
    else:
        assert sum(v[1] is not None for v in before.values()) == bound, before
    st = letters.run()
    assert (st["recordings_dropped"], st["albums_renamed"], st["artist_mbids_dropped"]) == (0, 0, 0)
    assert _decided(node.dsn) == before and _artists(node.dsn) == names and _signable(node.dsn) == signed


@pytest.mark.parametrize("title", ["Завод (live)", "Гудок"])
def test_the_copy_the_album_is_right_for_keeps_it(node, title):
    """Blind, an unknown album was a copy of another; that one keeps its card,
    its group and its recordings when the unknown leaves, or finds them again
    at the next pass where the card was by its id the unknown's."""
    from canon import letters
    node.make(EARLIER, albums=[ALBUMS[1], ("Дача (live)", UNKNOWN), (title, KNOWN)])
    good = [f"/music/Кино/{title}/{n:02d}.flac" for n in (1, 2, 3)]
    if title == "Гудок":        # a pass cut before the album took its group's name
        assert _write(node.dsn, f"UPDATE albums SET id = '{album_uuid('Дача (live)', 'Кино')}', title = 'Дача (live)' "
                                "WHERE title = 'Завод (live)'") == 1
    blind = _decided(node.dsn)
    assert [blind[path][1:3] for path in good] == [(song, True) for song, _ in KNOWN]
    node.give_letters()
    letters.run()
    now = _decided(node.dsn)
    assert [now[path][1:3] for path in good] == [(song, True) for song, _ in KNOWN]
    assert now["/music/Кино/Дача (live)/01.flac"][3:] == (None, "Дача (live)")
    if title == "Завод (live)":
        assert [now[path] for path in good] == [blind[path] for path in good]
    _passes(every=False)
    now = _decided(node.dsn)
    assert {now[path][3:] for path in good} == {("Завод (live)",) * 2}
    assert now["/music/Кино/Дача (live)/01.flac"][3:] == (None, "Дача (live)")


@pytest.mark.parametrize("how", ("the group's copy beside", "alone", "two discs of one folder"))
def test_an_album_whose_title_another_card_has_stays_where_it_is(node, how):
    """What MusicBrainz lists under that title is another record of his. Two
    discs of one folder are one copy, tagged by the first: the title is the one
    the two share."""
    from canon import letters
    mine = album_uuid("Дача (live)", "Кино")
    node.make(EARLIER, albums=[ALBUMS[1], ("Дача (live)", UNKNOWN)] + [("Завод (live)", KNOWN)] * (how == "the group's copy beside"))
    if how == "two discs of one folder":
        _write(node.dsn, """UPDATE media_files SET disc_number = least(track_number, 2),
                                   raw_album = 'Дача (live) CD' || least(track_number, 2) WHERE file_path LIKE '%/Дача (live)/%';
                            UPDATE album_variants SET raw_title = 'Дача (live) CD1' WHERE directory_path LIKE '%/Дача (live)'""")
    _write(node.dsn, f"INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence) "
                     f"VALUES ('{mine}', 'Дача (live)', gen_random_uuid(), 'phantom')")
    node.give_letters()
    assert letters.run()["albums_renamed"] == 0
    assert _decided(node.dsn)["/music/Кино/Дача (live)/01.flac"] == ("Кино", None, None, "Завод (live)", "Завод (live)")
    assert _write(node.dsn, f"SELECT 1 FROM album_variants WHERE album_id = '{mine}'") == 0
    _write(node.dsn, f"DELETE FROM albums WHERE id = '{mine}'")
    assert letters.run()["albums_renamed"] == 1
    assert _decided(node.dsn)["/music/Кино/Дача (live)/01.flac"][3:] == (None, "Дача (live)")


def test_an_album_one_right_recording_vouches_for_keeps_its_group(node):
    """Letters have nothing against it. A song of four names no album, says the pass after them (CANON-FLOOR-1)."""
    from canon import letters
    song = ("Звезда по имени Солнце (live)", 233)
    blind = node.make(EARLIER, albums=[ALBUMS[1], ("Дача (live)", [*UNKNOWN, song])],
                      groups=[GROUPS[0], ("Завод (live)", [*KNOWN, song])])
    assert [blind[f"/music/Кино/Дача (live)/{n:02d}.flac"][3] for n in range(1, 5)] == ["Завод (live)"] * 4
    node.give_letters()
    letters.run()
    for group, title in (("Завод (live)", "Завод (live)"), (None, "Дача (live)")):
        now = _decided(node.dsn)
        assert [now[f"/music/Кино/Дача (live)/{n:02d}.flac"][1:] for n in range(1, 5)] == [
            (None, None, group, title)] * 3 + [(song[0], True, group, title)]
        _passes(every=False)


@pytest.mark.parametrize("title", ["RГЄverie", "Lyubov Navsegda (Ladytron Remix)"])
def test_a_title_nobody_can_read_keeps_the_recording_at_its_place(node, title):
    """Garbled or romanized, it was right by what is left of it in ASCII; read
    whole it is no title of its own song."""
    from canon import letters
    song = {"R": "Rêverie", "L": "Любовь навсегда (Ladytron Remix)"}[title[0]]
    library = dict(albums=[("Nightbook", [("Lady Labyrinth", 325), ("Nightbook", 257), ("Indian Yellow", 392), (title, 280)])],
                   groups=[("Nightbook", [("Lady Labyrinth", 325), ("Nightbook", 257), ("Indian Yellow", 392), (song, 281)])],
                   artist="Ludovico Einaudi", known="Ludovico Einaudi")
    path = "/music/Ludovico Einaudi/Nightbook/04.flac"
    blind = node.make(EARLIER, **library)
    assert blind[path][1] == song
    node.give_letters()
    signed = _signable(node.dsn)
    letters.run()
    assert _decided(node.dsn) == blind and _signable(node.dsn) == signed
    _passes(every=False)
    assert _decided(node.dsn) == blind


def test_an_album_whose_own_title_names_its_group_keeps_it(node):
    """None of its files is a track of the group MusicBrainz has under its
    name: what it said of them goes, the group its tag says stays."""
    from canon import letters
    node.make(EARLIER, albums=[ALBUMS[1], ("Завод (live)", UNKNOWN)])
    node.give_letters()
    letters.run()
    _passes(every=False)
    now = _decided(node.dsn)
    assert [now[f"/music/Кино/Завод (live)/{n:02d}.flac"][1:] for n in (1, 2, 3)] == [
        (None, None, "Завод (live)", "Завод (live)")] * 3
