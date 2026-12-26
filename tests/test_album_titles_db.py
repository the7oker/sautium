"""Album titles in every script (KEY-SCRIPT-2, B-547), and the one-time step
that puts right what the key of before did (canon.album_titles,
album_titles_v1).

Until 2026-12-22 a title was compared by a-z and digits alone: two Cyrillic
albums in one folder were one, every Japanese album of an artist counted as
owned beside one of his, and an album MusicBrainz does not know took the
release group, and the name, of another. The step is held to one oracle: what
a first scan of the same files makes under today's key, with every listen,
rating, analysis and history card where it was.

On a real PostgreSQL — the module's scratch database. `old_node` is the code
as it stood: every reader of the key patched back to it."""

import random
import re
import string
import sys
from functools import partial
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import album_identity  # noqa: E402
import discography  # noqa: E402
import release_groups  # noqa: E402
import scanner  # noqa: E402
from canon import album_titles, card_names, content, occurrence  # noqa: E402
from discography import base_title, release_match_key, split_edition, title_residual  # noqa: E402
from tests import mb_fakes  # noqa: E402
from tests.mb_fakes import Slice, mbid  # noqa: E402
from uuid_utils import IDENTITY_RULE, album_uuid, artist_uuid  # noqa: E402

BAND, OTHERS = "Океан Мрій", "架空楽団"


# ---------------------------------------------------------------------------
# The key
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("a,b", [
    ("Берег", "БЕРЕГ (Deluxe Edition)"), ("Берег", "Берег [Remastered 2011]"), ("Голоси (Диск 2)", "Голоси CD1"),
    ("Голоси", "Голоси, диск 1"), ("春の歌", "春の歌（Remastered）"), ("Équinoxe", "Equinoxe - 2014 Remaster"),
    ("À vous", "A vous"), ("The Shore", "Shore"), ("П’ять хвилин", "П'ять хвилин"), ("Мёд", "Мед"),
    ("День & ніч", "День and ніч"), ("÷", "÷")])
def test_two_titles_of_one_album(a, b):
    assert release_match_key(a) == release_match_key(b) != ""


@pytest.mark.parametrize("a,b", [
    ("Берег", "Повінь"), ("春の歌", "秋の月"), ("Берег", "Берег (Live)"), ("÷", "×"), ("Берег 2", "Повінь 2"),
    ("Берег частина 1", "Берег частина 2"), ("Йод", "Иод"), ("Їжак", "Іжак")])
def test_two_albums_have_two_keys(a, b):
    assert release_match_key(a) != release_match_key(b)


def test_a_title_that_names_no_album_has_no_key():
    assert [release_match_key(t) for t in (None, "", "CD 2", "Disc 1", "Диск 2", "(Deluxe Edition)")] == [""] * 6


def _ascii_titles(seed: int, count: int) -> list:
    rnd = random.Random(seed)
    words = ["The", "A", "Live", "Deluxe Edition", "Remastered", "CD", "Disc 2", "LP 1", "Part II", "&", "and", "Help",
             "(Mono)", "[Bonus Tracks]", "- 2011 Remaster", ": Anniversary Edition", "(DVD)", "Vol. 1", "1984", "R.E.M."]
    return [rnd.choice([" ", "  ", " - ", ": "]).join(
        rnd.choice(words) if rnd.random() < .6 else "".join(
            rnd.choice(string.printable[:95]) for _ in range(rnd.randint(1, 8)))
        for _ in range(rnd.randint(1, 5))) for _ in range(count)]


def _old_residual(title, group_name):
    """discography.title_residual as it stood."""
    d, name = (title or "").strip(), album_titles._old_plain(group_name)
    if d and album_titles._old_plain(d) != name:
        for rx in album_titles._TRAIL_MARKERS:
            m = rx.search(d)
            if m and album_titles._old_plain(rx.sub("", d)) == name:
                return m.group(1).strip()
    return None


def _old_same_group(a, b):
    """release_groups._same_group as it stood, asked of every pair."""
    if a["mbid"] and a["mbid"] == b["mbid"]:
        return True
    if a["loose"] or b["loose"] or not set(a["arts"]) & set(b["arts"]):
        return False
    return bool(release_match_key(a["title"]) and release_match_key(a["title"]) == release_match_key(b["title"])
                or title_residual(a["title"], b["title"]) or title_residual(b["title"], a["title"]))


def test_the_canon_reads_the_neighbours_it_read():
    """The pairs are found by key since 2026-12-26 (TILE-GROUP-1), not each asked."""
    rnd = random.Random(3)
    names = ["Tide", "Tide", "Night", "The Night", "÷", "CD 2", "", "Берег", "春の歌", "Tide & Night"]
    marks = ["", "", " (Live)", " [2003]", " - Live", ": Two", " (Deluxe Edition)", " (Disc 1)", " Disc 2", "()", " ( )",
             " – Remixes (Vol. 1)", "（ライブ）", " (Deluxe) (Live)", " -", " (Live) "]
    for _ in range(3000):
        rows = [{"id": str(n), "title": rnd.choice(names) + rnd.choice(marks) + rnd.choice(["", "", rnd.choice(marks)]),
                 "mbid": rnd.choice([None, None, None, "g1", "g2"]), "loose": rnd.random() < .05,
                 "arts": rnd.sample("abc", rnd.choice([0, 1, 1, 2]))} for n in range(rnd.randint(2, 9))]
        parts = [{n} for n in range(len(rows))]
        for n, a in enumerate(rows):
            for k in range(n):
                x, y = (next(p for p in parts if i in p) for i in (n, k))
                if x is not y and _old_same_group(a, rows[k]):
                    parts.remove(y)
                    x |= y
        assert sorted(sorted(int(a["id"]) for a in c) for c in release_groups.edition_clusters(rows)) \
            == sorted(map(sorted, parts)), rows


def test_no_ascii_title_with_a_letter_or_a_digit_changed_its_key():
    titles = [t for t in _ascii_titles(1, 40000) if re.search("[A-Za-z0-9]", t)]
    assert len(titles) > 35000
    assert not [t for t in titles if release_match_key(t) != album_titles.old_title_key(t)]
    # the folder's key, but where the part a disc's mark leaves is symbols alone ("!!! CD 1")
    moved = {t for t in titles if album_identity._album_key(t) != album_titles.old_album_key(t)}
    assert all(album_titles.old_album_key(t) == "" and not re.search("[A-Za-z0-9]", album_identity._album_key(t))
               for t in moved)
    pairs = [(t, u) for t in titles[:3000] for u in (split_edition(t)[0], t.rsplit(" ", 1)[0], titles[7])
             if re.search("[A-Za-z0-9]", u) and album_titles.old_title_key(u)]
    assert not [p for p in pairs if title_residual(*p) != _old_residual(*p)]
    assert not [p for p in pairs if release_groups.names_edition(*p) != album_titles.old_names_edition(*p)]


def test_a_folder_named_disc_in_ukrainian_is_a_disc():
    assert [album_identity.dir_disc(f"/m/Голоси/{d}") for d in ("Диск 2", "диск1", "CD 3", "Дискотека 80")] \
        == ["2", "1", "3", None]


def test_the_folder_rule_parts_two_albums_of_one_folder():
    def f(album, n):
        return {"album": album, "disc": 1, "track": n, "artist_key": BAND, "artist": BAND, "path": f"{album}{n}"}
    for a, b in (("Берег", "Повінь"), ("春の歌", "秋の月"), ("÷", "×"), ("Shore", "Flood")):
        got = album_identity.assign_dir_albums(f"/m/{BAND}/All", [f(a, n) for n in (1, 2)] + [f(b, n) for n in (1, 2, 3)])
        assert {p: t for p, (t, *_r) in got.items()} == {f"{a}1": a, f"{a}2": a, **{f"{b}{n}": b for n in (1, 2, 3)}}


# ---------------------------------------------------------------------------
# A node
# ---------------------------------------------------------------------------

@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    mb_fakes.FakeMusicBrainz().install(monkeypatch)
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
        c.execute("TRUNCATE genres, tags, hqp_endpoints, listening_sessions, album_residue_asked CASCADE")
        # the node holds the dump: its canon decides on its own rows
        c.execute("""INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '"test"')
                     ON CONFLICT DO NOTHING""")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


OLD_DISC_FOLDER = re.compile(r"^(?:cd|disc|disk|lp|side)\s*[-_.]?\s*(\d+|[a-d])(?![\w])", re.IGNORECASE)


@pytest.fixture
def old_node(monkeypatch):
    """The readers of the title key as they stood before 2026-12-22."""
    def context():
        m = pytest.MonkeyPatch()
        m.setattr(scanner, "assign_dir_albums",
                  partial(album_identity.assign_dir_albums, key=album_titles.old_album_key))
        # an empty key joined a sibling folder as any other did: here it is a
        # blank, which today's guard (scanner._Albums.resolve) lets by
        for mod in (scanner, occurrence):
            m.setattr(mod, "group_key", lambda t, c: (album_titles.old_group_key(t, c)[0] or " ",
                                                      album_titles.old_group_key(t, c)[1]))
        m.setattr(album_identity, "_DIR_DISC_RE", OLD_DISC_FOLDER)
        m.setattr(card_names, "names_edition", album_titles.old_names_edition)
        m.setattr(content, "_another_version", lambda titles, rg: False)     # nor did it ask (2026-12-25)
        m.setattr(content, "base_title", album_titles.old_title_key)
        for mod in (discography, release_groups):
            m.setattr(mod, "release_match_key", album_titles.old_title_key)
            m.setattr(mod, "title_residual", _old_residual)
        m.setattr(release_groups, "compare_key", album_titles._old_plain)
        return m

    class Old:
        def __enter__(self):
            self.m = context()

        def __exit__(self, *_):
            self.m.undo()
    return Old


def _file(folder, name, title, artist, album, track, disc=1, credit=None, year=None, seconds=200.0, cue=None):
    return (folder, {
        "file_path": f"{folder}/{name}.flac", "title": title, "artist": artist, "album_artist": credit or artist,
        "album": album, "track_number": track, "disc_number": disc, "duration_seconds": seconds, "cue_start_seconds": cue,
        "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16,
        "date": year, "release_year": int(year) if year else None})


def _album(folder, title, songs, artist=BAND, disc=1, year=None, seconds=200.0, **kw):
    return [_file(folder, f"{title} {disc}-{n:02d}".replace("/", " "), s, artist, title, n, disc, year=year,
                  seconds=seconds + 7 * n, **kw) for n, s in enumerate(songs, 1)]


def _scan(entries, sink=scanner.LOCAL_FILES):
    scanner.import_metadata(list(entries), sink=sink, stats={})


def _wipe(cur):
    cur.execute("TRUNCATE listening_history, listening_sessions, tracks, albums, artists, genres CASCADE")


def _state(cur, table="media_files", path="file_path"):
    cur.execute(f"""SELECT f.{path} AS path, f.id, al.id::text AS album, al.title, al.release_year AS year,
                           al.musicbrainz_id::text AS grp, t.id::text AS track, f.disc_number AS disc, f.track_number AS n
                      FROM {table} f JOIN tracks t ON t.id = f.track_id JOIN album_variants av ON av.id = f.album_variant_id
                      JOIN albums al ON al.id = av.album_id ORDER BY 1""")
    return {r["path"]: dict(r) for r in cur.fetchall()}


def _shelf(cur):
    """{album title: its files}"""
    out = {}
    for r in _state(cur).values():
        out[r["title"]] = out.get(r["title"], 0) + 1
    return out


def _live(cur):
    """The owner's life on every file: a listen, an analysis and its record, a
    rating on every album, a history card with every file in it."""
    cur.execute("""INSERT INTO listening_history (track_id, media_file_id, started_at, completed)
                   SELECT track_id, id, now() - id * interval '1 min', true FROM media_files""")
    cur.execute("""WITH s AS (INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, imported,
                                                            media_file_id, is_lossless, bit_depth)
                              SELECT track_id, 'AQAA' || id, duration_seconds, false, id, true, 16 FROM media_files
                              RETURNING id, track_id)
                   INSERT INTO audio_features (track_id, analysis_source_id)
                   SELECT DISTINCT ON (track_id) track_id, id FROM s ORDER BY track_id, id""")
    cur.execute("UPDATE albums SET user_rating = 4")
    cur.execute("""WITH c AS (INSERT INTO listening_sessions (origin, title, track_count, ended_at)
                              SELECT 'mix', 'Everything', count(*), now() FROM media_files RETURNING id)
                   INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id)
                   SELECT c.id, f.id, f.track_id, f.id, av.album_id
                     FROM c, media_files f JOIN album_variants av ON av.id = f.album_variant_id""")
    cur.execute("""INSERT INTO listening_sessions (origin, title, origin_album_id, seed_track_id, seed_media_file_id,
                                                   ended_at)
                   SELECT 'track', f.raw_track_name, av.album_id, f.track_id, f.id, now()
                     FROM media_files f JOIN album_variants av ON av.id = f.album_variant_id""")


def _life_holds(cur, files: int, rated: int) -> None:
    """Every row of the owner's life is there, on its music."""
    cur.execute("""SELECT count(*) AS n FROM listening_history lh
                     JOIN media_files f ON f.id = lh.media_file_id AND f.track_id = lh.track_id""")
    assert cur.fetchone()["n"] == files
    # one record a track is all a track holds: two tracks that are one again
    # (a title two albums carry) keep the better, as every merge does
    cur.execute("""SELECT count(*) AS tracks, count(a.track_id) AS analysed FROM (SELECT DISTINCT track_id FROM media_files) f
                     LEFT JOIN audio_features a ON a.track_id = f.track_id AND EXISTS (
                          SELECT 1 FROM analysis_sources s JOIN media_files m ON m.id = s.media_file_id
                           WHERE s.id = a.analysis_source_id AND s.track_id = f.track_id AND m.track_id = f.track_id
                             AND s.chromaprint = 'AQAA' || m.id)""")
    r = cur.fetchone()
    assert r["tracks"] == r["analysed"]
    cur.execute("SELECT count(*) AS n FROM albums WHERE user_rating = 4")
    assert cur.fetchone()["n"] == rated
    for sql in ("""SELECT count(*) AS n FROM session_tracks st JOIN media_files f
                       ON f.id = st.media_file_id AND f.track_id = st.track_id
                     JOIN album_variants av ON av.album_id = st.album_id
                    WHERE EXISTS (SELECT 1 FROM media_files x WHERE x.album_variant_id = av.id AND x.track_id = f.track_id)
                      AND av.id = f.album_variant_id""",
                """SELECT count(*) AS n FROM listening_sessions ls JOIN media_files f ON f.id = ls.seed_media_file_id
                     JOIN album_variants av ON av.id = f.album_variant_id AND av.album_id = ls.origin_album_id
                    WHERE ls.origin = 'track' AND ls.seed_track_id = f.track_id"""):
        cur.execute(sql)
        assert cur.fetchone()["n"] == files, sql


SONGS = ["Вступ", "Рух", "Дим", "Сіль", "Tide", "Wave", "潮"]
TITLES = ["Берег", "Повінь", "Світанок", "Течія", "Голоси", "Берег (Deluxe Edition)", "Повінь (Live)", "春の歌", "秋の月",
          "春の歌（ライブ）", "Shore", "Current", "Ηχώ", "Équinoxe", "÷", "×", "Голоси CD1", "Голоси CD2", "Берег 2",
          "Повінь 2", "CD 2"]


def _library(rnd) -> list:
    """An untidy library: albums in one folder, a folder an album, boxes with
    and without disc folders, a disc number on a lone disc."""
    out, year = {}, 1990
    for artist in (BAND, "Shoreline"):
        root = f"/music/{artist}"
        for _ in range(rnd.randint(1, 5)):
            album, shape, year = rnd.choice(TITLES), rnd.random(), year + 1
            # a song or more other albums may carry too, and one of its own
            songs = [rnd.choice(SONGS) + (f" {n}" if rnd.random() < .7 else "") for n in range(1, rnd.randint(1, 4))]
            songs.insert(rnd.randint(0, len(songs)), f"Пісня {year}")
            folder, discs = f"{root}/{year} - {album}", [rnd.choice([1, 1, 1, 2])]
            if shape < .5:
                folder, discs = f"{root}/All", [1]
            elif shape > .8:
                folder, discs = f"{root}/{year} - box", [1, 2]
            split = rnd.random() < .7
            for d in discs:
                for e in _album(folder + (f"/CD{d}" if len(discs) > 1 and split else ""), album, songs, artist, d, str(year)):
                    out.setdefault(e[1]["file_path"], e)
    return sorted(out.values(), key=lambda e: e[1]["file_path"])


@pytest.mark.parametrize("block", range(4))
def test_the_step_makes_what_a_first_scan_makes_and_keeps_the_owners_life(cur, old_node, block):
    """Random libraries scanned by the code of before, then the step. Left
    out of the comparison, by design: a folder the walk reads again
    (`reread`), a card kept under the name most of its files bear
    (`cards_kept`), two cards a first scan would make one (the key joins them
    now: the step takes apart, it never joins), and two copies of one title a
    third album had brought together ("Берег" and "Берег (Deluxe Edition)":
    one card of two copies, where a first scan makes two of one tile)."""
    parted = {"copies_parted": 0, "folders_parted": 0}
    for seed in range(block * 20, block * 20 + 20):
        entries = _library(random.Random(seed))
        _wipe(cur)
        with old_node():
            _scan(entries)
        _live(cur)
        before = _state(cur)
        cards = len({r["album"] for r in before.values()})
        st = album_titles.run()
        got = _state(cur)
        assert {p: r["id"] for p, r in got.items()} == {p: r["id"] for p, r in before.items()}
        _life_holds(cur, len(entries), rated=cards)
        cur.execute("""SELECT count(*) AS n FROM albums al
                        WHERE NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)""")
        assert cur.fetchone()["n"] == 0
        again = album_titles.run()
        assert _state(cur) == got and (again["files"], again["tracks_settled"]) == (0, 0), seed
        parted = {k: n + st[k] for k, n in parted.items()}
        _wipe(cur)
        _scan(entries)
        fresh = _state(cur)

        def whole(state, path):
            return {p for p, r in state.items() if r["album"] == state[path]["album"]}
        for p, r in fresh.items():
            mine = whole(got, p)
            if (st["reread"] or st["cards_kept"]) and "/All/" in p or mine < whole(fresh, p) \
                    or mine > whole(fresh, p) and len({release_match_key(e[1]["album"]) for e in entries
                                                       if e[1]["file_path"] in mine}) == 1:
                continue
            assert {k: got[p][k] for k in r if k not in ("id", "year")} == {
                k: r[k] for k in r if k not in ("id", "year")}, (seed, p)
            assert got[p]["year"] in {fresh[q]["year"] for q in whole(fresh, p)} | {
                int(e[1]["date"]) for e in entries if e[1]["file_path"] in mine}, (seed, p)
    assert min(parted.values()) >= 2, parted


def test_two_albums_in_one_folder_come_apart(cur, old_node):
    """The rating stays on the card that keeps the album, and the song both
    albums hold is one track again."""
    folder = f"/music/{BAND}"
    entries = (_album(folder, "Повінь", ["Хвиля", "Сіль", "Кінець", "Вступ"], year="2005")
               + _album(folder, "Світанок", ["Рух", "Дим", "Вступ"], year="1999"))
    with old_node():
        _scan(entries)
    assert _shelf(cur) == {"Повінь": 7}
    _live(cur)
    st = album_titles.run()
    assert (st["folders_parted"], st["files"], st["reread"]) == (1, 3, 0)
    assert _shelf(cur) == {"Повінь": 4, "Світанок": 3}
    cur.execute("SELECT title, release_year, user_rating::float FROM albums ORDER BY 1")
    assert [tuple(r.values()) for r in cur.fetchall()] == [("Повінь", 2005, 4.0), ("Світанок", 1999, None)]
    cur.execute("SELECT count(*) AS n, max(occurrence) AS k FROM tracks WHERE title = 'Вступ'")
    assert dict(cur.fetchone()) == {"n": 1, "k": 1}
    _life_holds(cur, 7, rated=1)


def test_the_owners_no_to_a_group_goes_with_the_album(cur):
    """An album that gets another id keeps his "Not this one" to the
    assistant's pick, as it keeps its rating."""
    from canon.identity import _update_album_uuid
    from database import get_db_context
    _scan(_album(f"/music/{BAND}/2005", "Повінь", ["Хвиля"]) + _album(f"/music/{BAND}/2006", "Світанок", ["Рух"]))
    cur.execute("INSERT INTO ai_album_refusals (album_id, mbid) SELECT id, gen_random_uuid() FROM albums RETURNING mbid::text")
    said = {r["mbid"] for r in cur.fetchall()}
    old, new = (str(album_uuid(t, BAND)) for t in ("Повінь", "Світанок"))
    with get_db_context() as db:
        _update_album_uuid(db, old, new)
        db.commit()
    cur.execute("SELECT album_id::text AS album, mbid::text FROM ai_album_refusals")
    assert {(r["album"], r["mbid"]) for r in cur.fetchall()} == {(new, m) for m in said}


def test_a_tag_that_names_no_album_joins_a_disc_folder_alone(cur):
    """"CD 1" and "CD 2" name no album: in two folders named as discs they are
    one album's, in two folders of other names two albums."""
    def folders(*names):
        _wipe(cur)
        _scan([e for n, name in enumerate(names, 1)
               for e in _album(f"/music/{BAND}/{name}", f"CD {n}", [f"Пісня {n}"], disc=n)])
        return len(_shelf(cur))
    assert folders("Диск 1", "Диск 2") == 1
    assert folders("2001 - Берег", "2005 - Повінь") == 2


def test_a_double_album_leaves_its_neighbours_together(cur, old_node):
    """Three folders with disc numbers of their own had joined one album: the
    two that are one album's discs leave as one album, not as two."""
    def folder(name):
        return f"/music/{BAND}/{name}"
    entries = (_album(folder("2001 - Берег"), "Берег", ["а", "б", "в"]) + _album(folder("2005 - Голоси CD2"), "Голоси", ["г"], disc=2)
               + _album(folder("2005 - Голоси CD3"), "Голоси", ["ґ"], disc=3) + _album(folder("2009 - Течія"), "Течія", ["д"], disc=4))
    with old_node():
        _scan(entries)
    assert _shelf(cur) == {"Берег": 6}
    st = album_titles.run()
    assert st["copies_parted"] == 3 and _shelf(cur) == {"Берег": 3, "Голоси": 2, "Течія": 1}


def test_one_mistyped_tag_does_not_rename_the_card(cur, old_node):
    """A letter lost in one file's album tag: today's rule would name the
    folder's album after the folder. The card keeps the name nine of its files
    bear."""
    folder = f"/music/{BAND}/2005 - Повінь [FLAC]"
    entries = _album(folder, "Повінь", [f"Пісня {n}" for n in range(1, 11)])
    entries[4][1]["album"] = "Повнь"
    with old_node():
        _scan(entries)
    st = album_titles.run()
    assert (st["cards_kept"], st["files"]) == (1, 0) and _shelf(cur) == {"Повінь": 10}


def test_an_album_with_a_lost_song_is_not_folded_away(cur, old_node):
    """Two albums of one folder, one without its first song: the folder rule
    makes loose tracks of all twenty, the step leaves the card as it was. A
    pile of single songs under the name of one goes where a first scan puts
    it."""
    folder = f"/music/{BAND}"
    lost = _album(folder, "Повінь", [f"Пісня {n}" for n in range(1, 11)]) + _album(folder, "Світанок", [f"Мить {n}" for n in range(11)])[1:]
    with old_node():
        _scan(lost)
    st = album_titles.run()
    assert (st["cards_kept"], st["files"]) == (1, 0) and _shelf(cur) == {"Повінь": 20}
    _wipe(cur)
    with old_node():
        _scan([e for n, t in enumerate(("Берег", "Повінь", "Течія", "Голоси"), 3)
               for e in [_file(folder, t, f"Пісня {t}", BAND, t, n)]])
    assert len(_shelf(cur)) == 1
    album_titles.run()
    assert _shelf(cur) == {album_identity.LOOSE_NAME: 4}


def test_cue_slices_of_two_albums_in_one_folder_come_apart(cur, old_node):
    folder = f"/music/{BAND}"
    entries = [_file(folder, album, f"{album} {n}", BAND, album, n, cue=float(200 * (n - 1)))
               for album in ("Повінь", "Світанок") for n in (1, 2, 3)]
    with old_node():
        _scan(entries)
    cur.execute("SELECT count(DISTINCT album_variant_id) AS n FROM media_files")
    assert cur.fetchone()["n"] == 1
    album_titles.run()
    cur.execute("""SELECT al.title, count(*) AS n FROM media_files f JOIN album_variants av ON av.id = f.album_variant_id
                     JOIN albums al ON al.id = av.album_id GROUP BY 1 ORDER BY 1""")
    assert [tuple(r.values()) for r in cur.fetchall()] == [("Повінь", 3), ("Світанок", 3)]


def test_an_hqplayers_library_comes_apart_too(cur, old_node):
    cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
    sink = scanner.FileSink("hqplayer", cur.fetchone()["id"])
    folder = f"/smb/{BAND}"
    entries = _album(folder, "Повінь", ["Хвиля", "Сіль"]) + _album(folder, "Світанок", ["Рух", "Дим", "Лід"])
    with old_node():
        _scan(entries, sink)
    album_titles.run()
    got = _state(cur, "hqp_library_files", "hqp_path")
    assert {r["title"] for r in got.values()} == {"Повінь", "Світанок"}
    cur.execute("SELECT count(*) AS n FROM album_variants WHERE hqp_endpoint_id = %s", (sink.hqp_endpoint_id,))
    assert cur.fetchone()["n"] == 2


def test_a_latin_library_is_left_alone(cur, old_node):
    folder = "/music/Shoreline"
    entries = (_album(folder, "Shore", ["Tide", "Wave"], "Shoreline") + _album(folder, "Flood", ["Rain"], "Shoreline"))
    _scan(entries)
    cur.execute("UPDATE artists SET last_mb_sync = now(), last_album_sync = now()")
    before = _state(cur)
    assert not any(v for v in album_titles.run().values())
    assert _state(cur) == before


def test_the_owners_of_such_titles_are_asked_again_and_no_one_else(cur):
    """A typographer's apostrophe or dash is not ASCII and changes no key."""
    _scan(_album(f"/music/{BAND}", "Берег", ["а"]) + _album("/music/Shoreline", "Don’t Look – Part One", ["Tide"], "Shoreline")
          + _album("/music/Étoile", "Équinoxe", ["Un"], "Étoile"))
    cur.execute("UPDATE artists SET last_mb_sync = now(), last_album_sync = now()")
    assert album_titles.run()["canon_woken"] == 2
    cur.execute("SELECT name, last_mb_sync IS NULL AS canon, last_album_sync IS NULL AS shelf FROM artists")
    assert {tuple(r.values()) for r in cur.fetchall()} == {
        ("Shoreline", False, False), ("Étoile", True, True), (BAND, True, True)}


# ---------------------------------------------------------------------------
# MusicBrainz
# ---------------------------------------------------------------------------

def _mb(cur, artist, albums: dict) -> dict:
    """MusicBrainz knows the artist's albums ({title: songs}), each song at the
    length `_album` gives it; {title: its group's MBID}."""
    s = Slice(cur.connection.cursor())
    a = s.artist(mbid(), artist)
    c = s.credit((a, artist))
    out = {}
    for title, songs in albums.items():
        out[title] = mbid()
        s.release(mbid(), title, s.release_group(out[title], title, c), c,
                  [(song, 200000 + 7000 * n, mbid()) for n, song in enumerate(songs, 1)])
    return out


KNOWN = [f"Берегова {n}" for n in range(1, 6)]
UNKNOWN = [f"Зоряна {w}" for w in ("ніч", "мить", "путь", "тінь")]


def _canon():
    from canon.content import canonicalize_pending
    canonicalize_pending()


def _groups(cur):
    return {r["title"]: r["grp"] for r in _state(cur).values()}


@pytest.mark.parametrize("known,other", [("Берег", "Повінь (Live)"), ("Берег", "Повінь (2011)"), ("Берег 2", "Повінь 2"),
                                         ("春の歌", "秋の月 (Live)"), ("The Shore", "The Flood (Live)")])
def test_an_album_musicbrainz_does_not_know_keeps_its_name(cur, known, other):
    grp = _mb(cur, BAND, {known: KNOWN})
    _scan(_album(f"/music/{BAND}/{known}", known, KNOWN) + _album(f"/music/{BAND}/{other}", other, UNKNOWN))
    _canon()
    assert _groups(cur) == {known: grp[known], other: None}


def test_an_edition_still_joins_its_album(cur):
    """The rule the key serves: "Берег (Mono)" that MusicBrainz does not know
    is an edition of "Берег". "Берег (Live)" is a concert, and none."""
    grp = _mb(cur, BAND, {"Берег": KNOWN})
    _scan([f for tag, songs in (("Берег", KNOWN), ("Берег (Mono)", UNKNOWN), ("Берег (Live)", [f"{s} знову" for s in UNKNOWN]))
           for f in _album(f"/music/{BAND}/{tag}", tag, songs)])
    _canon()
    assert _groups(cur) == {"Берег": grp["Берег"], "Берег (Mono)": grp["Берег"], "Берег (Live)": None}


def test_an_album_named_after_another_takes_its_own_title_back(cur, old_node):
    grp = _mb(cur, BAND, {"Берег": KNOWN})
    other = _album(f"/music/{BAND}/Повінь CD1", "Повінь (Live)", UNKNOWN[:2], year="2011") \
        + _album(f"/music/{BAND}/Повінь CD2", "Повінь (Live)", UNKNOWN[2:], disc=2, year="2011")
    with old_node():
        _scan(_album(f"/music/{BAND}/Берег", "Берег", KNOWN, year="2001") + other)
        _canon()
    assert _groups(cur) == {"Берег": grp["Берег"], "Берег (Повінь, Live)": grp["Берег"]}
    cur.execute("INSERT INTO genres (id, name) VALUES (gen_random_uuid(), 'Чуже') RETURNING id")
    genre = cur.fetchone()["id"]
    cur.execute("""INSERT INTO album_genres (album_id, genre_id, source)
                   SELECT id, %s, 'musicbrainz' FROM albums WHERE title LIKE 'Берег (%%'""", (genre,))
    cur.execute("""UPDATE albums SET cover_url = 'https://coverartarchive.org/release-group/' || musicbrainz_id || '/front'
                    WHERE title LIKE 'Берег (%'""")
    _live(cur)
    before = _state(cur)
    st = album_titles.run()
    assert (st["names_given_back"], st["groups_kept"], st["files"]) == (1, 0, 4)
    after = _state(cur)
    assert _groups(cur) == {"Берег": grp["Берег"], "Повінь (Live)": None}
    assert {r["album"] for p, r in after.items() if "Повінь" in p} == {str(album_uuid("Повінь (Live)", BAND))}
    assert {p: r["track"] for p, r in after.items()} == {p: r["track"] for p, r in before.items()}
    cur.execute("""SELECT release_year, cover_url, user_rating::float, (SELECT count(*) FROM album_genres g WHERE g.album_id = al.id)
                     FROM albums al WHERE title = 'Повінь (Live)'""")
    assert tuple(cur.fetchone().values()) == (2011, None, 4.0, 0)
    _life_holds(cur, 9, rated=2)
    assert album_titles.run()["files"] == 0
    _canon()            # and the canon of today leaves it so
    assert _groups(cur) == {"Берег": grp["Берег"], "Повінь (Live)": None}


@pytest.mark.parametrize("title,tags,called", [
    ("Повінь (Live)", ["Повінь (Live)"], None), ("Повінь", ["Повінь (CD1)", "Повінь (CD2)"], "Берег (Повінь)"),
    ("Повінь", ["Повінь (CD1)", "Повінь (CD2)"], "Повінь (CD1)")],
    ids=["an album", "a set in one folder", "a set called after its first disc"])
def test_a_title_another_card_has_is_not_given_back(cur, old_node, title, tags, called):
    """The discography lists another record of that title: the album would have its group and its tracks. A set in one
    folder is one copy, tagged by its first disc: the title is the one its discs share, whatever the set is called."""
    grp = _mb(cur, BAND, {"Берег": KNOWN})
    with old_node():
        _scan(_album(f"/music/{BAND}/Берег", "Берег", KNOWN)
              + [f for d, tag in enumerate(tags) for f in _album(f"/music/{BAND}/Повінь", tag, UNKNOWN[d::len(tags)], disc=d + 1)])
        _canon()
    # today's canon refuses a set the group that a node of before gave it
    if called:
        cur.execute("UPDATE albums SET title = %s, id = %s, musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' "
                    "WHERE title = 'Повінь'", (called, str(album_uuid(called, BAND)), grp["Берег"]))
    listed = str(album_uuid(title, BAND))
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence) "
                "VALUES (%s, %s, gen_random_uuid(), 'phantom')", (listed, title))
    before = _state(cur)
    assert {r["grp"] for r in before.values()} == {grp["Берег"]}
    assert album_titles.run()["names_given_back"] == 0 and _state(cur) == before
    cur.execute("DELETE FROM albums WHERE id = %s", (listed,))
    assert album_titles.run()["names_given_back"] == 1 and _groups(cur) == {"Берег": grp["Берег"], title: None}


def test_the_discs_of_one_album_are_judged_together(cur, old_node):
    """Each disc had taken the group as a card of its own, and one of them
    holds more of its songs than not: they are one album again, called what
    the two tags share, for the two together are not the group's."""
    grp = _mb(cur, BAND, {"Берег": KNOWN + UNKNOWN})
    discs = _album(f"/music/{BAND}/Найкраще/CD1", "Повінь CD1", [f"Рідна {w}" for w in ("річ", "ніч", "путь", "мить", "мова")]) \
        + _album(f"/music/{BAND}/Найкраще/CD2", "Повінь CD2", KNOWN[:2] + ["Інша пісня"], disc=2)
    _scan(_album(f"/music/{BAND}/Берег", "Берег", KNOWN + UNKNOWN))
    _canon()
    _scan(discs)
    with old_node():
        cur.execute("SELECT id FROM album_variants WHERE directory_path LIKE '%/CD2'")
        two = cur.fetchone()["id"]
        cur.execute("""INSERT INTO albums (id, title) VALUES (gen_random_uuid(), 'Берег (Повінь CD2)') RETURNING id""")
        cur.execute("UPDATE album_variants SET album_id = %s WHERE id = %s", (cur.fetchone()["id"], two))
    cur.execute("UPDATE albums SET title = 'Берег (Повінь CD1)', id = gen_random_uuid() WHERE title = 'Повінь'")
    cur.execute("""UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified'
                    WHERE title LIKE 'Берег (%%'""", (grp["Берег"],))
    cur.execute("""UPDATE media_files f SET recording_mbid = r.gid FROM mb_recording r
                    WHERE r.name = f.raw_track_name AND f.file_path LIKE '%/CD2/%'""")
    st = album_titles.run()
    assert (st["names_given_back"], st["groups_kept"]) == (2, 0)
    assert _shelf(cur) == {"Берег": 9, "Повінь": 8} and _groups(cur)["Повінь"] is None
    assert album_titles.run()["files"] == 0


def test_a_copy_parted_from_a_positional_one_takes_its_title_back(cur, old_node):
    """The editions step gives both rows it makes of an album the confidence of
    the one: a copy no position bound is no copy the positions bound."""
    grp = _mb(cur, BAND, {"Берег": KNOWN})
    with old_node():
        _scan(_album(f"/music/{BAND}/Берег", "Берег", KNOWN) + _album(f"/music/{BAND}/П", "Повінь (Live)", UNKNOWN))
        _canon()
    cur.execute("UPDATE albums SET mb_match_confidence = 'positional'")
    cur.execute("""UPDATE album_variants SET positional_bound = TRUE WHERE raw_title = 'Берег'""")
    assert album_titles.run()["names_given_back"] == 1
    assert _groups(cur) == {"Берег": grp["Берег"], "Повінь (Live)": None}


@pytest.mark.parametrize("name", ["Povin", "Повінь"])
def test_the_card_of_a_group_stays_with_the_files_of_the_group(cur, old_node, name):
    """One folder, scanned album by album: the copy is named by the first
    three songs, the group, the name and the rating are the ten others'."""
    grp = _mb(cur, BAND, {name: KNOWN + UNKNOWN})
    folder = f"/music/{BAND}"
    with old_node():
        _scan(_album(folder, "Світанок", ["Рух", "Дим", "Лід"]))
        _scan(_album(folder, "Повінь (Deluxe Edition)", KNOWN + UNKNOWN))
    cur.execute("""UPDATE media_files f SET recording_mbid = r.gid FROM mb_recording r WHERE r.name = f.raw_track_name""")
    cur.execute("UPDATE albums SET title = %s, id = %s, musicbrainz_id = %s, mb_match_confidence = 'overlap_verified', "
                "user_rating = 5", (name, str(album_uuid(name, BAND)), grp[name]))
    assert _shelf(cur) == {name: 12}
    album_titles.run()
    cur.execute("SELECT title, user_rating::float, musicbrainz_id::text FROM albums ORDER BY user_rating")
    assert [tuple(r.values()) for r in cur.fetchall()] == [(name, 5.0, grp[name]), ("Світанок", None, None)]
    assert _shelf(cur) == {name: 9, "Світанок": 3}
    assert album_titles.run()["files"] == 0


def test_a_listen_goes_with_its_file_off_a_track_another_album_keeps(cur, old_node):
    """The second "Вступ" of a merged card shared its track with the second
    one of an album that has two: its file goes back to the first place, and
    its listen with it."""
    folder = f"/music/{BAND}"
    with old_node():
        _scan(_album(folder, "Повінь", ["Вступ", "Хвиля"]) + _album(folder, "Світанок", ["Рух", "Дим", "Вступ"])
              + _album(f"/music/{BAND}/Берег", "The Shore", ["Вступ", "Тиша", "Вступ"]))
    cur.execute("SELECT count(*) AS n FROM media_files f JOIN tracks t ON t.id = f.track_id WHERE t.occurrence = 2")
    assert cur.fetchone()["n"] == 2
    _live(cur)
    album_titles.run()
    cur.execute("SELECT count(*) AS n FROM media_files f JOIN tracks t ON t.id = f.track_id WHERE t.occurrence = 2")
    assert cur.fetchone()["n"] == 1
    cur.execute("""SELECT count(*) AS n FROM listening_history lh
                     JOIN media_files f ON f.id = lh.media_file_id AND f.track_id = lh.track_id""")
    assert cur.fetchone()["n"] == 8


def test_a_title_no_album_can_bear_stops_nothing(cur, old_node):
    folder = f"/music/{BAND}"
    with old_node():
        _scan(_album(folder, "Повінь", ["Хвиля", "Сіль"]))
        long = _album(folder, "Світанок", ["Рух", "Дим"])
        _scan(long)
    cur.execute("UPDATE media_files SET raw_album = repeat('Світ', 200) WHERE raw_album = 'Світанок'")
    assert album_titles.run()["files"] == 0 and _shelf(cur) == {"Повінь": 4}


def test_a_group_the_files_are_of_stays_whatever_the_title_says(cur, old_node):
    """An album tagged in other words, bound by its tracks: the old gate let it
    in, today's would not, its files are the group's."""
    grp = _mb(cur, BAND, {"Берег": KNOWN})
    with old_node():
        _scan(_album(f"/music/{BAND}/x", "Узбережжя", KNOWN))
        _canon()
    cur.execute("UPDATE albums SET user_rating = 5")
    st = album_titles.run()
    assert (st["names_given_back"], st["groups_kept"]) == (0, 1)
    assert _groups(cur) == {"Берег": grp["Берег"]}


@pytest.mark.parametrize("why", ["user", "positional", "imported", "pick", "no rows"])
def test_a_group_of_another_word_stays(cur, old_node, why):
    grp = _mb(cur, BAND, {"Берег": KNOWN})
    with old_node():
        _scan(_album(f"/music/{BAND}/Берег", "Берег", KNOWN) + _album(f"/music/{BAND}/П", "Повінь (Live)", UNKNOWN))
        _canon()
    if why == "user":
        cur.execute("UPDATE albums SET mb_match_confidence = 'user' WHERE title LIKE 'Берег (%'")
    elif why == "positional":
        cur.execute("""UPDATE album_variants SET positional_bound = TRUE
                        WHERE album_id IN (SELECT id FROM albums WHERE title LIKE 'Берег (%')""")
    elif why == "imported":
        cur.execute("UPDATE albums SET imported = TRUE WHERE title LIKE 'Берег (%'")
    elif why == "pick":
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) SELECT id, 1, 1 FROM albums WHERE title LIKE 'Берег (%'")
    else:
        cur.execute("TRUNCATE mb_track, mb_medium CASCADE")
    assert album_titles.run()["names_given_back"] == 0
    assert _groups(cur)["Берег (Повінь, Live)"] == grp["Берег"]


def test_the_missing_albums_of_every_script_are_offered(cur):
    from discography import sync_artist_discography
    for artist, owned, all_ in ((BAND, ["Берег", "Течія"], ["Берег", "Течія", "Крига", "Сім вітрів"]),
                                (OTHERS, ["春の歌"], ["春の歌", "夏の海"]), ("Symbol Trio", ["÷"], ["÷", "×"])):
        for t in owned:
            _scan(_album(f"/music/{artist}/{t}", t, ["а", "б"], artist))
        s = Slice(cur.connection.cursor())
        g = mbid()
        c = s.credit((s.artist(g, artist), artist))
        for t in all_:
            s.release(mbid(), t, s.release_group(mbid(), t, c), c, [(f"{t} {n}", 200000, mbid()) for n in (1, 2)])
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                    (g, str(artist_uuid(artist))))
        sync_artist_discography(str(artist_uuid(artist)), artist)
        cur.execute("""SELECT array_agg(al.title ORDER BY al.title) AS titles FROM albums al
                         JOIN album_artists aa ON aa.album_id = al.id AND aa.artist_id = %s
                        WHERE NOT EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)""", (str(artist_uuid(artist)),))
        assert cur.fetchone()["titles"] == sorted(set(all_) - set(owned))


def test_the_titles_of_every_script_say_whose_group_an_album_may_have():
    rows = [{"id": t, "title": t, "arts": [str(artist_uuid(BAND))]} for t in
            ["Берег", "Берег (Deluxe Edition)", "Повінь (Live)", "春の歌", "春の歌（ライブ）", "秋の月", "÷", "×"]]
    assert [[a["id"] for a in c] for c in release_groups.edition_clusters(rows)] == [
        ["Берег", "Берег (Deluxe Edition)"], ["Повінь (Live)"], ["春の歌", "春の歌（ライブ）"], ["秋の月"], ["÷"], ["×"]]
    assert [release_groups.simplify_edition_name(*a) for a in (
        ("Берег (Повна версія)", "Берег"), ("春の歌（ライブ）", "春の歌"), ("Берег", "Берег"), ("Повінь (Live)", "Берег"))] \
        == ["Повна версія", "ライブ", None, "Повінь (Live)"]


def test_the_canons_base_title_reads_an_ascii_title_as_before(cur):
    """The name gates fold the title without its edition as they fold
    MusicBrainz's name (content._norm): of an ASCII title, what the key of
    before was."""
    titles = [t for t in _ascii_titles(2, 5000) if album_titles.old_title_key(t)]
    cur.execute(f"SELECT {content._norm('t')} AS k FROM unnest(%s::text[]) WITH ORDINALITY u(t, i) ORDER BY i",
                ([base_title(t) for t in titles],))
    assert [r["k"] for r in cur.fetchall()] == [album_titles.old_title_key(t) for t in titles]


def test_no_identity_changed():
    """The rule names no id: a peer that did not update meets the same ids."""
    assert IDENTITY_RULE == 2
    assert str(album_uuid("Équinoxe", "Shoreline")) != str(album_uuid("Equinoxe", "Shoreline"))
