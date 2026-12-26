"""The comparison key (backend/compare_key.py, KEY-SCRIPT-2: B-546, B-547):
what it calls one name, and that Python and PostgreSQL (public.compare_key)
answer alike — for every code point, whatever the character type of the
database: a launcher's is C, where PostgreSQL's own classes know no letter
outside ASCII."""

import random
import sys
import unicodedata
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

from compare_key import compare_key, fold, sql  # noqa: E402

MIGRATIONS = REPO / "desktop" / "migrations"

ONE_NAME = [
    ("Équinoxe", "Equinoxe"), ("Göttinger Sinfonie", "gottinger sinfonie"), ("Dvořák", "DVORAK"),
    ("Smørrebrød", "Smorrebrod"), ("Łódź", "Lodz"), ("İstanbul", "istanbul"), ("Straße", "STRASSE"),
    ("Œuvres", "Oeuvres"), ("Þórsmörk", "Thorsmork"), ("Ελλάδα", "ελλαδα"),
    ("Ёлка", "Елка"), ("ПОВІНЬ", "повінь"), ("П’ята хвиля", "П'ята хвиля"), ("Пʼята хвиля", "П`ята хвиля"),
    ("ＡＢＣ　１２", "abc 12"), ("ｶﾞﾗｽ", "ガラス"), ("春の歌（一）", "春の歌 一"), ("Ⅱ", "ii"),
    ("Part—One", "part - one"), ("so\u00ADft", "soft"), ("שָׁלוֹם", "שלום"), ("Acme™ Sound", "Acme Sound"),
]
TWO_NAMES = [
    ("Йод", "Иод"), ("Їжак", "Іжак"), ("Ґава", "Гава"), ("ガラス", "カラス"), ("Берег", "Течія"),
    ("春の歌", "秋の月"), ("÷", "×"), ("!!!", "???"), ("+", "="), ("R.E.M.", "Rem"), ("कि", "का"),
]


@pytest.mark.parametrize("a,b", ONE_NAME)
def test_two_spellings_of_one_name_have_one_key(a, b):
    assert compare_key(a) == compare_key(b) != ""


@pytest.mark.parametrize("a,b", TWO_NAMES)
def test_two_names_have_two_keys(a, b):
    assert compare_key(a) != compare_key(b)


def test_only_a_blank_text_has_the_empty_key():
    assert [compare_key(t) for t in (None, "", "  ", "\u200b", "\u3000")] == [""] * 5
    assert compare_key("!!!") == "!!!" and fold("!!!") == ""


def test_the_migrations_hold_the_modules_sql():
    assert sql() in (MIGRATIONS / "001_initial.sql").read_text(encoding="utf-8")
    assert sql() in (MIGRATIONS / "132_compare_key.sql").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module", params=["a Docker node's", "a launcher's, character type C"])
def cur(request):
    from psycopg2 import connect, sql as s
    from tests.conftest import PG, _admin
    admin = _admin()
    if admin is None:
        pytest.skip("no PostgreSQL")
    name = "sautium_test_compare_key" + ("_c" if "type C" in request.param else "")
    kind = s.SQL(" TEMPLATE template0 ENCODING 'UTF8' LOCALE_PROVIDER icu ICU_LOCALE 'und' LOCALE 'C'"
                 if "type C" in request.param else "")
    with admin.cursor() as c:
        c.execute(s.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(s.Identifier(name)))
        c.execute(s.SQL("CREATE DATABASE {}").format(s.Identifier(name)) + kind)
    conn = connect(dbname=name, **PG)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute(sql())
        yield c
    conn.close()
    with admin.cursor() as c:
        c.execute(s.SQL("DROP DATABASE {} WITH (FORCE)").format(s.Identifier(name)))
    admin.close()


def _keys(cur, texts):
    cur.execute("SELECT compare_key(t) FROM unnest(%s::text[]) WITH ORDINALITY u(t, i) ORDER BY i", (texts,))
    return [k for k, in cur.fetchall()]


def _apart(cur, texts):
    """The texts the two engines key otherwise."""
    return [(ascii(t), ascii(compare_key(t)), ascii(k))
            for t, k in zip(texts, _keys(cur, texts)) if compare_key(t) != k]


def _in_every_place(c: str) -> str:
    """A code point alone, inside a word, under a mark, and as the mark of a
    letter that keeps its marks (ガ, й)."""
    return f"{c} a{c}b {c}\u0301 \u30ab{c} \u0438{c}\u0306"


def test_the_engines_agree_on_every_code_point(cur):
    points = [chr(n) for n in range(1, 0x110000) if not 0xD800 <= n <= 0xDFFF]
    runs = [points[i:i + 32] for i in range(0, len(points), 32)]
    wrong = []
    for i in range(0, len(runs), 2000):
        part = runs[i:i + 2000]
        texts = ["|".join(map(_in_every_place, run)) for run in part]
        for run, t, key in zip(part, texts, _keys(cur, texts)):
            if compare_key(t) != key:
                wrong += _apart(cur, [_in_every_place(c) for c in run]) or [ascii(t)]
    assert not wrong, wrong[:20]


def test_the_engines_agree_on_a_text_of_one_symbol(cur):
    """Where fold() is empty the key is the text's own (own_text)."""
    symbols = [c for c in map(chr, range(1, 0x30000)) if not 0xD800 <= ord(c) <= 0xDFFF and not fold(c)]
    assert len(symbols) > 5000
    assert not _apart(cur, symbols + [f" {c}\u3000{c}" for c in symbols])


BLOCKS = [(0x20, 0x24F), (0x300, 0x36F), (0x370, 0x3FF), (0x400, 0x52F), (0x591, 0x5F4), (0x600, 0x6FF),
          (0x900, 0x97F), (0xE01, 0xE5B), (0x1100, 0x11FF), (0x1200, 0x137F), (0x1E00, 0x1FFF), (0x2000, 0x206F),
          (0x3041, 0x30FF), (0x4E00, 0x9FFF), (0xAC00, 0xD7A3), (0xFB00, 0xFB4F), (0xFF01, 0xFFEF)]


def _random_texts(seed: int, count: int) -> list:
    rnd = random.Random(seed)

    def word() -> str:
        block = rnd.choice(BLOCKS)
        return "".join(chr(rnd.randint(*(block if rnd.random() < .85 else (0x300, 0x36F))))
                       for _ in range(rnd.randint(1, 9)))
    return [rnd.choice([" ", "-", "'", "’", "ʼ"]).join(word() for _ in range(rnd.randint(1, 4)))
            for _ in range(count)]


def test_the_engines_agree_on_random_texts(cur):
    assert not _apart(cur, _random_texts(546, 40000))


def test_the_key_is_one_for_both_unicode_forms_and_its_own_key():
    for t in _random_texts(547, 40000):
        key = compare_key(t)
        assert key == compare_key(unicodedata.normalize("NFC", t)) == compare_key(unicodedata.normalize("NFD", t))
        assert compare_key(key) == key


def test_no_ascii_name_with_a_letter_or_a_digit_changed_its_genre_key(cur):
    """The key of before 132 kept a-z0-9 of the lowered name alone."""
    rnd = random.Random(132)
    names = ["".join(chr(rnd.randint(32, 126)) for _ in range(rnd.randint(1, 14))) for _ in range(20000)]
    cur.execute("""SELECT count(*), count(*) FILTER (WHERE old <> new) FROM (
                       SELECT regexp_replace(lower(t), '[^a-z0-9]', '', 'g') AS old,
                              replace(compare_key(t), ' ', '') AS new FROM unnest(%s::text[]) t) k
                    WHERE old <> ''""", (names,))
    told, changed = cur.fetchone()
    assert told > 15000 and changed == 0


# ---------------------------------------------------------------------------
# The genres
# ---------------------------------------------------------------------------

@pytest.fixture
def library(scratch_dsn, monkeypatch):
    import mb_fakes
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    with conn.cursor() as c:
        yield c
        for t in ("artist_tags", "tags", "genres", "artists"):
            c.execute(f"DELETE FROM {t}")
    conn.close()
    pool.closeall()
    engine.dispose()


def _artist(cur, name: str, *tags: str) -> str:
    from uuid_utils import artist_uuid, tag_uuid
    aid = str(artist_uuid(name))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
    for t in tags:
        cur.execute("INSERT INTO tags (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (str(tag_uuid(t)), t))
        cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) VALUES (%s, %s, 90, 'lastfm')",
                    (aid, str(tag_uuid(t))))
    return aid


def test_a_genre_of_another_script_is_its_own(library):
    """Every such genre had one empty key: the artist wore them all, and each
    one's page listed the same artists."""
    from genre_queries import artist_genres
    from routers.genres import _page_sql
    from uuid_utils import genre_uuid
    from db_pool import db_query
    for g in ("Фольк", "Поп", "歌謡曲", "Musique Concrète", "Nu Jazz"):
        library.execute("INSERT INTO genres (id, name) VALUES (%s, %s)", (str(genre_uuid(g)), g))
    folk = _artist(library, "Гурт Вигадка", "фольк")
    kayo = _artist(library, "架空楽団", "歌謡曲", "nu-jazz")
    tape = _artist(library, "Tape Studio", "musique concrete", "електроніка")
    assert {a: sorted(r["name"] for r in artist_genres(a)) for a in (folk, kayo, tape)} == {
        folk: ["Фольк"], kayo: ["Nu Jazz", "歌謡曲"], tape: ["Musique Concrète"]}
    shown = {g: [r["name"] for r in db_query(_page_sql(False), {
        "id": str(genre_uuid(g)), "phantoms": True, "limit": 60, "offset": 0})]
        for g in ("Фольк", "Поп", "歌謡曲", "Musique Concrète")}
    assert shown == {"Фольк": ["Гурт Вигадка"], "Поп": [], "歌謡曲": ["架空楽団"], "Musique Concrète": ["Tape Studio"]}


def test_the_delta_gives_a_node_of_before_the_same_columns(library):
    """132 over the columns 109 made, twice, against the schema 001 makes."""
    state = """SELECT table_name, generation_expression FROM information_schema.columns
                WHERE column_name = 'name_key' AND table_name IN ('genres', 'tags') ORDER BY 1"""
    library.execute(state)
    of_001 = library.fetchall()
    _artist(library, "Гурт Вигадка", "фольк", "nu-jazz")
    for t in ("genres", "tags"):
        library.execute(f"ALTER TABLE {t} ALTER COLUMN name_key SET EXPRESSION AS "
                        "(regexp_replace(lower(name), '[^a-z0-9]', '', 'g'))")
    for t in ("media_files", "hqp_library_files"):      # their key is 146's
        library.execute(f"ALTER TABLE {t} DROP COLUMN album_key")
    library.execute("DROP FUNCTION compare_key(text)")
    for _ in range(2):
        library.execute((MIGRATIONS / "132_compare_key.sql").read_text(encoding="utf-8"))
        library.execute(state)
        assert library.fetchall() == of_001
        library.execute("SELECT array_agg(name_key ORDER BY name_key) FROM tags")
        assert library.fetchone()[0] == ["nujazz", "фольк"]
    library.execute("SELECT indexname FROM pg_indexes WHERE indexname IN ('idx_tags_name_key', 'idx_genres_name_key')")
    assert len(library.fetchall()) == 2
    for _ in range(2):
        library.execute((MIGRATIONS / "146_card_names.sql").read_text(encoding="utf-8"))


def test_gear_and_hqplayer_names_keep_every_script():
    from gear_registry import _name_keys
    from hqp_library import label
    assert set(_name_keys("Vérité Ⅱ (open)")) & set(_name_keys("Verite 2")) == {"verite 2"}
    assert _name_keys("Навушники Один") == ["навушники один"] and _name_keys("(x)") == []
    assert label("Студія", "HQPlayer Desktop") == "HQPlayer Desktop · Студія"
    assert label("HQPlayer-Embedded", "HQPlayer Embedded") == label("***", "HQPlayer Embedded") == "HQPlayer Embedded"
