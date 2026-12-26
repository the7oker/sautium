"""The Latin form beside a name in another script (LATIN-NAME-1, B-656):
MusicBrainz's own, by the rule of sql_queries.mb_latin_name, one row of the
table a case; and on every route whose page shows artists the form comes with
them. Display alone: the name, the id and the order are as they were.

On a real PostgreSQL built from the migrations — skipped without a cluster."""

import itertools
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")

import mb_fakes  # noqa: E402
from sql_queries import ARTIST_LATIN, _beyond_latin  # noqa: E402

PERSON, GROUP, LEGAL = 1, 2, 2
_ids = itertools.count(5_000_000)


def en(name, *, type_=1, locale="en", primary=True) -> tuple:
    """An alias: MusicBrainz's primary English one, unless said otherwise."""
    return name, locale, primary, type_


def wears(name) -> tuple:
    """An alias with no locale: another way the artist is written."""
    return name, None, None, None


def mb(name, sort_name, *aliases, type_=PERSON) -> dict:
    return {"name": name, "sort_name": sort_name, "aliases": aliases, "type": type_}


def _hold(cur, artist: dict) -> str:
    """The artist in this node's MusicBrainz rows; his MBID."""
    gid, mb_id = str(uuid.uuid4()), next(_ids)
    cur.execute("INSERT INTO mb_artist (id, gid, name, sort_name, type) VALUES (%s, %s, %s, %s, %s)",
                (mb_id, gid, artist["name"], artist["sort_name"], artist["type"]))
    for name, locale, primary, type_ in artist["aliases"]:
        cur.execute("INSERT INTO mb_artist_alias (id, artist, name, sort_name, locale, primary_for_locale, type) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)", (next(_ids), mb_id, name, name, locale, primary, type_))
    return gid


def _card(cur, name: str, *held) -> str:
    """An artist of the library, bound to each of `held`: a MusicBrainz
    artist (mb), or None for an MBID this node has no row for."""
    aid = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
    for artist in held:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                    (_hold(cur, artist) if artist else str(uuid.uuid4()), aid))
    return aid


HISAISHI = ("久石譲", "Hisaishi, Joe")
VYSOTSKY = mb("Владимир Высоцкий", "Vysotsky, Vladimir")
TSOI = mb("Виктор Цой", "Tsoi, Viktor")

RULE = {
    # his primary English alias, and what is none
    "the English alias": ("久石譲", [mb(*HISAISHI, en("Joe Hisaishi"))], "Joe Hisaishi"),
    "an alias of no type": ("久石譲", [mb(*HISAISHI, en("Jo Hisaishi", type_=None))], "Jo Hisaishi"),
    "another language's": ("久石譲", [mb(*HISAISHI, en("Joe Hisaishi", locale="de"))], "Hisaishi Joe"),
    "an English one, not the primary": ("久石譲", [mb(*HISAISHI, en("Joe Hisaishi", primary=False))], "Hisaishi Joe"),
    "an English one not in Latin": ("久石譲", [mb(*HISAISHI, en("久石 譲"))], "Hisaishi Joe"),
    "two of them: the first": ("久石譲", [mb(*HISAISHI, en("Joe Hisaishi"), en("Jo Hisaishi"))], "Joe Hisaishi"),
    # a legal name: left out, its order taken where the words are the sort name's
    "a legal name": ("宗次郎", [mb("宗次郎", "Sojiro", en("Soichiro Fujishita", type_=LEGAL))], "Sojiro"),
    "a legal name's other words": ("제이", [mb("제이", "Kim, J.", en("Jay Kim", type_=LEGAL))], "Kim J."),
    "a legal name's order": (
        "松任谷由実", [mb("松任谷由実", "Matsutoya, Yumi", en("Yumi Matsutoya", type_=LEGAL))], "Yumi Matsutoya"),
    "a legal name's order, accents and case aside": (
        "大野雄二", [mb("大野雄二", "Ōno, Yūji", en("YUJI Ono", type_=LEGAL))], "YUJI Ono"),
    "a legal name with a comma has no order": (
        "星野源", [mb("星野源", "Hoshino, Gen", en("Hoshino, Gen", type_=LEGAL))], "Hoshino Gen"),
    "two legal names: the first": (
        "星野源", [mb("星野源", "Hoshino, Gen", en("Gen Hoshino", type_=LEGAL), en("GEN Hoshino", type_=LEGAL))],
        "Gen Hoshino"),
    "a turned name needs no legal one's order": (
        "Земфира Рамазанова", [mb("Земфира Рамазанова", "Ramazanova, Zemfira",
                                  en("Ramazanova Zemfira", type_=LEGAL))], "Zemfira Ramazanova"),
    # his own name, where the card wears an alias of it
    "an alias of a Latin name": (
        "ガブリエル・フォーレ", [mb("Gabriel Fauré", "Fauré, Gabriel", wears("ガブリエル・フォーレ"))], "Gabriel Fauré"),
    "an alias of a name in the script": (
        "Высоцкий", [mb("Владимир Высоцкий", "Vysotsky, Vladimir", wears("Высоцкий"))], "Vladimir Vysotsky"),
    # the sort name
    "a person's, turned": ("Владимир Высоцкий", [VYSOTSKY], "Vladimir Vysotsky"),
    "of an artist of no type, turned": (
        "Владимир Высоцкий", [mb("Владимир Высоцкий", "Vysotsky, Vladimir", type_=None)], "Vladimir Vysotsky"),
    "Hebrew, turned": ("מרגלית צנעני", [mb("מרגלית צנעני", "Tzan'ani, Margalit")], "Margalit Tzan'ani"),
    "Han, not turned": ("坂本龍一", [mb("坂本龍一", "Sakamoto, Ryuichi")], "Sakamoto Ryuichi"),
    "kana, not turned": ("さだまさし", [mb("さだまさし", "Sada, Masashi")], "Sada Masashi"),
    "Hangul, not turned": ("조용필", [mb("조용필", "Cho, Yong-pil")], "Cho Yong-pil"),
    "a group's with no comma": ("Кино", [mb("Кино", "Kino", type_=GROUP)], "Kino"),
    "a group's with a comma": ("Песняры", [mb("Песняры", "Pesnyary, The", type_=GROUP)], None),
    "two commas": ("Иоганн Штраус", [mb("Иоганн Штраус", "Strauss, Johann, Jr.")], None),
    "not in Latin itself": ("武川アイ", [mb("武川アイ", "武川アイ")], None),
    "partly in Latin": ("武川アイ", [mb("武川アイ", "Ai 武川")], None),
    "with no letter at all": ("六六六", [mb("六六六", "666")], None),
    # an apostrophe: a soft or a hard sign's goes, the name's own stays
    "a soft sign's": ("Мумий Тролль", [mb("Мумий Тролль", "Mumiy Troll'", type_=GROUP)], "Mumiy Troll"),
    "a soft sign's in a turned name": ("Игорь Тальков", [mb("Игорь Тальков", "Tal’kov, Igor’")], "Igor Talkov"),
    "a hard sign's": ("Объект", [mb("Объект", "Obʺekt", type_=GROUP)], "Obekt"),
    "the name's own": ("Веня Д'ркин", [mb("Веня Д'ркин", "D'rkin, Venya")], "Venya D'rkin"),
    "the name's own, beside a soft sign": (
        "Мар'яна Садовська", [mb("Мар'яна Садовська", "Sadovska, Mar'yana")], "Mar'yana Sadovska"),
    # whose name it is
    "the name but for its marks": ("Леонид Федоров", [mb("Леонид Фёдоров", "Fyodorov, Leonid")], "Leonid Fyodorov"),
    "a joint credit bound to one of its people": ("Виктор Цой & Юрий Каспарян", [TSOI], None),
    "a garbled tag": ("Frйderic Galliano", [mb("Frédéric Galliano", "Galliano, Frédéric")], None),
    # which MusicBrainz artist it is
    "two that agree": (
        "Кино", [mb("Кино", "Kino", type_=GROUP), mb("Кино", "Кино", en("Kino"), type_=GROUP)], "Kino"),
    "two that do not": ("Кино", [mb("Кино", "Kino", type_=GROUP), mb("Кино", "Cinema", type_=GROUP)], None),
    "two, one with no form": ("Кино", [mb("Кино", "Kino", type_=GROUP), mb("Кино", "Кино", type_=GROUP)], None),
    "an MBID with no row here": ("Кино", [None], None),
    "two, one with no row here": ("Кино", [mb("Кино", "Kino", type_=GROUP), None], None),
    "no MBID": ("Кино", [], None),
    # nothing to say
    "Latin letters with accents": ("Björk", [mb("Björk", "Björk", en("Bjork"))], None),
    "Latin letters past the accents": ("Nguyễn Lê", [mb("Nguyễn Lê", "Lê, Nguyễn", en("Nguyen Le"))], None),
    "digits": ("1349", [mb("1349", "1349", en("Thirteen Forty-Nine"), type_=GROUP)], None),
    "signs": ("∆", [mb("∆", "∆", en("alt-J"), type_=GROUP)], None),
}


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node with the MusicBrainz dump, its catalogue and library empty."""
    for conn in mb_fakes.dump_fed(scratch_dsn, monkeypatch):
        with conn.cursor() as cur:
            cur.execute("TRUNCATE genres, tags CASCADE")
            yield cur


@pytest.mark.parametrize("case", RULE)
def test_the_form_musicbrainz_has(node, case):
    name, held, form = RULE[case]
    aid = _card(node, name, *held)
    node.execute(f"SELECT a.name, {ARTIST_LATIN} FROM artists a WHERE a.id = %s", (aid,))
    assert node.fetchone() == (name, form)


def test_an_alias_of_another_artist_is_not_his(node):
    """MusicBrainz holds a joint credit as an alias of one more artist: the
    card's MBID is still one of its people's."""
    _hold(node, mb("Дуэт", "Duet", wears("Виктор Цой & Юрий Каспарян"), type_=GROUP))
    aid = _card(node, "Виктор Цой & Юрий Каспарян", TSOI)
    node.execute(f"SELECT {ARTIST_LATIN} FROM artists a WHERE a.id = %s", (aid,))
    assert node.fetchone() == (None,)


@pytest.mark.parametrize("latin", ["Björk", "Łona", "Nguyễn Lê", "Ænima", "ʻAlī", "ﬁnal", "ＡＢＣ", "Ⅳ", "Mª José",
                                   "AC/DC", "1349", "!!!", "_", "∆", ""])
def test_latin_letters_and_signs_are_no_other_script(node, latin):
    node.execute("SELECT " + _beyond_latin("%s"), (latin,))
    assert node.fetchone() == (False,)


@pytest.mark.parametrize("other", ["Кино", "Μίκης", "巫娜", "さだ", "コブクロ", "조용필", "עפרה", "فيروز", "ไทย", "Frйderic"])
def test_a_letter_of_another_script_is_seen_in_a_database_of_any_locale(node, other):
    node.execute("SELECT " + _beyond_latin("""(%s COLLATE "C")"""), (other,))
    assert node.fetchone() == (True,)


def test_a_name_in_latin_letters_costs_no_read(node):
    """The Library is mostly such names: their rows ask nothing of MusicBrainz."""
    def reads(aid: str) -> dict:
        node.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) SELECT {ARTIST_LATIN} FROM artists a WHERE a.id = %s", (aid,))
        loops, plans = {}, [node.fetchone()[0][0]["Plan"]]
        while plans:
            plan = plans.pop()
            plans += plan.get("Plans", ())
            if "Relation Name" in plan:
                loops[plan["Relation Name"]] = loops.get(plan["Relation Name"], 0) + plan["Actual Loops"]
        return loops
    read = reads(_card(node, "Кино", mb("Кино", "Kino", type_=GROUP)))
    assert read["artist_mbids"] and read["mb_artist"]
    read = reads(_card(node, "Björk", mb("Björk", "Björk")))
    assert read["artist_mbids"] == read["mb_artist"] == read["mb_artist_alias"] == 0


# -- the routes --------------------------------------------------------------------


@pytest.fixture
def library(node, monkeypatch):
    """Two owned artists of one album, each with a listen: Высоцкий, whose
    neighbour by our own list is Кино, and Björk, whose Last.fm neighbour he
    is; a genre of the album's, tagging all three."""
    import lastfm
    from routers import genres
    monkeypatch.setattr(lastfm, "ask_genre", lambda genre_id, name: None)
    monkeypatch.setattr(genres, "active_hqp_endpoint", lambda: None)
    ids = {"vysotsky": _card(node, "Владимир Высоцкий", VYSOTSKY),
           "bjork": _card(node, "Björk", mb("Björk", "Björk", en("Bjork"))),
           "kino": _card(node, "Кино", mb("Кино", "Kino", type_=GROUP)),
           "album": str(uuid.uuid4()), "genre": str(uuid.uuid4())}
    node.execute("INSERT INTO albums (id, title) VALUES (%s, 'Together')", (ids["album"],))
    node.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/lib/Together') RETURNING id",
                 (ids["album"],))
    variant = node.fetchone()[0]
    for n, artist in enumerate(("vysotsky", "bjork"), start=1):
        track = str(uuid.uuid4())
        node.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"Song {n}"))
        node.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                     (track, ids[artist]))
        node.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                     (ids["album"], ids[artist]))
        node.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, track_number, "
                     "duration_seconds) VALUES (%s, %s, %s, 'FLAC', %s, 200)",
                     (track, variant, f"/lib/Together/{n}.flac", n))
        node.execute("INSERT INTO listening_history (track_id, started_at, duration_listened, completed) "
                     "VALUES (%s, now() - interval '1 hour', 200, TRUE)", (track,))
    node.execute("INSERT INTO artist_kin (artist_id, kin_artist_id, reason, position) "
                 "VALUES (%s, %s, 'member_of', 1)", (ids["vysotsky"], ids["kino"]))
    node.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                 "VALUES (%s, %s, 0.9, 'lastfm')", (ids["bjork"], ids["vysotsky"]))
    node.execute("INSERT INTO genres (id, name) VALUES (%s, 'Bard')", (ids["genre"],))
    node.execute("INSERT INTO album_genres (album_id, genre_id, source) VALUES (%s, %s, 'lastfm')",
                 (ids["album"], ids["genre"]))
    node.execute("INSERT INTO tags (id, name) VALUES (%s, 'Bard')", (str(uuid.uuid4()),))
    for artist, weight in (("vysotsky", 90), ("bjork", 80), ("kino", 70)):
        node.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) "
                     "SELECT %s, id, %s, 'lastfm' FROM tags WHERE name = 'Bard'", (ids[artist], weight))
    return ids


V, B, K = ("Владимир Высоцкий", "Vladimir Vysotsky"), ("Björk", None), ("Кино", "Kino")


def _said(artists) -> list:
    return [(a["name"], a["latin"]) for a in artists]


def test_the_artist_page_and_its_neighbours(library):
    from routers import artists
    page = artists.get_artist(library["vysotsky"], sort=None, mbid=None)
    assert (page["name"], page["latin"]) == V
    assert _said(t for t in page["similar_artists"] if t["source"] == "ours") == [K]
    page = artists.get_artist(library["bjork"], sort=None, mbid=None)
    assert (page["name"], page["latin"]) == B
    assert _said(t for t in page["similar_artists"] if t["source"] == "lastfm") == [V]


def test_homes_favourite_artists(library):
    from routers import home
    assert sorted(_said(home.get_favourite_artists(limit=10)["artists"])) == sorted([V, B])


def test_the_genre_page_and_its_see_all(library):
    from routers import genres
    assert _said(genres.get_genre(library["genre"])["artists"]) == [V, B, K]
    assert _said(genres.get_genre_artists(library["genre"], offset=1)["artists"]) == [B, K]


def test_the_search_and_a_list_by_a_filter(library):
    from routers import discovery

    def found(**asked) -> list:
        return [(r["artist"], r["latin"]) for r in discovery.run_search(target="artist", limit=20, **asked)["results"]]
    assert found(q="высоцкий") == [V]
    assert found(q="björk") == [B]
    assert sorted(found(genres=["Bard"])) == sorted([V, B])


def test_the_artists_on_an_album(library):
    from routers import albums
    assert sorted(_said(albums.get_album(library["album"], variant_id=None)["artists"])) == sorted([V, B])


def test_the_musicbrainz_search(library, node):
    """MusicBrainz's own artists, bound here or not."""
    from routers import discovery
    _hold(node, mb(*HISAISHI, en("Joe Hisaishi")))

    def found(q: str) -> list:
        answer = discovery.mb_search(q=q, limit=5, place="discovery")
        assert answer["available"] is True and "remote" not in answer
        return _said(answer["artists"])
    assert found("владимир высоцкий") == [V]
    assert found("joe hisaishi") == [("久石譲", "Joe Hisaishi")]
    assert found("björk") == [B]
