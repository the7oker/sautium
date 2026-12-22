"""The one key two spellings of a title, a genre or a tag are compared by, in
every script (KEY-SCRIPT-1, B-546 and B-547): "Équinoxe" is "Equinoxe",
"Ёлка" is "елка" and "ＡＢＣ" is "abc", while "й" stays apart from "и", "ї"
from "і", "ґ" from "г" and "ガ" from "カ", which are letters of their own.

fold() is its words: compatibility forms and case folded (NFKC, full case
folding), the marks taken off Latin and Greek letters alone, ё read as е, the
letters no decomposition opens (ø, đ, ł, æ …) spelt out, a Hebrew or Arabic
text's vowel signs dropped, and every run of punctuation, symbols and
apostrophes one space. compare_key() is fold(), and for a text that holds no
word ("÷", "!!!") the text itself, so "÷" is never "×". "" is a blank text's
alone, and a comparison never takes two of them for one name.

It is no identity: uuid_utils.normalize names the rows, and nothing signed,
synced or carried is made of this key.

PostgreSQL computes the same key (public.compare_key: genres.name_key and
tags.name_key are stored under it), from the same classes: sql() is its
source, which 001_initial.sql and its delta hold word for word
(tests/test_compare_key.py). Both sides read explicit code points and never a
class of the engine's ([[:alnum:]], \\w): those follow the engine's Unicode
version, and a launcher's database, whose character type is C, knows no letter
outside ASCII there. A change of the key comes with a delta that states the
function again and rewrites the two columns (ALTER COLUMN … SET EXPRESSION):
a stored key does not follow its function's body.
"""

import re
import unicodedata

# The classes are written as both engines' regular expressions read them.
# Dropped to nothing: the default-ignorable code points (the soft hyphen, the
# joiners, the variation selectors, the byte order mark).
_DROPPED = (
    r"\u00AD\u034F\u061C\u115F-\u1160\u17B4-\u17B5\u180B-\u180F\u200B-\u200F\u202A-\u202E\u2060-\u206F"
    r"\u3164\uFE00-\uFE0F\uFEFF\uFFA0\U000E0000-\U000E0FFF"
)
# Read as a space before anything else: the code points whose case folding or
# decomposition came after Unicode 14 (the oldest table a node runs: Python
# 3.11's), so that every version answers alike, and the two signs NFKC would
# spell as letters of the word before them (™, ℠).
_LATE = (
    r"\u1C89\uA7CB-\uA7CC\uA7DA\uA7DC\U00010D50-\U00010D65\U00010EFD-\U00010EFF\U000113CE-\U000113D0"
    r"\U00011F41-\U00011F42\U0001612F\U0001CCD6-\U0001CCF9\U0001E030-\U0001E06D\U0001E4EC-\U0001E4EE"
    r"\U0001E5EF\u2120\u2122"
)
# What only one side of a comparison writes: Hebrew points, Arabic vowel signs,
# the tatweel
_SIGNS = (
    r"\u0591-\u05BD\u05BF\u05C1-\u05C2\u05C4-\u05C5\u05C7\u0610-\u061A\u0640\u064B-\u065F\u0670"
    r"\u06D6-\u06DC\u06DF-\u06E4\u06E7-\u06E8\u06EA-\u06ED"
)
# The letters whose combining marks go: Latin (with those the folding leaves
# whole) and Greek
_LATIN_GREEK = (
    r"a-z\u0131\u00E6\u0153\u00F8\u0111\u0142\u0127\u0167\u00FE\u00F0\u014B\u0259\u025B\u0254\u0251"
    r"\u03B1-\u03C9"
)
_MARKS = r"\u0300-\u036F"
# What parts two words: the categories P, S, Z, Cc, Cf and Co, a run going
# across the code points nobody assigned, with every apostrophe (' ’ ‘ ` ´ and
# the modifier letters ʼ ʹ ʻ ʽ)
_BREAKS = (
    r"\u0001-\u002F\u003A-\u0040\u005B-\u0060\u007B-\u00A9\u00AB-\u00B1\u00B4\u00B6-\u00B8\u00BB\u00BF"
    r"\u00D7\u00F7\u02B9\u02BB-\u02BD\u02C2-\u02C5\u02D2-\u02DF\u02E5-\u02EB\u02ED\u02EF-\u02FF\u0375"
    r"\u037E\u0384-\u0385\u0387\u03F6\u0482\u055A-\u055F\u0589-\u058F\u05BE\u05C0\u05C3\u05C6\u05F3-\u060F"
    r"\u061B-\u061F\u066A-\u066D\u06D4\u06DD-\u06DE\u06E9\u06FD-\u06FE\u0700-\u070F\u07F6-\u07F9"
    r"\u07FE-\u07FF\u0830-\u083E\u085E\u0888\u0890-\u0891\u08E2\u0964-\u0965\u0970\u09F2-\u09F3"
    r"\u09FA-\u09FB\u09FD\u0A76\u0AF0-\u0AF1\u0B70\u0BF3-\u0BFA\u0C77\u0C7F\u0C84\u0D4F\u0D79\u0DF4\u0E3F"
    r"\u0E4F\u0E5A-\u0E5B\u0F01-\u0F17\u0F1A-\u0F1F\u0F34\u0F36\u0F38\u0F3A-\u0F3D\u0F85\u0FBE-\u0FC5"
    r"\u0FC7-\u0FDA\u104A-\u104F\u109E-\u109F\u10FB\u1360-\u1368\u1390-\u1399\u1400\u166D-\u166E\u1680"
    r"\u169B-\u169C\u16EB-\u16ED\u1735-\u1736\u17D4-\u17D6\u17D8-\u17DB\u1800-\u180A\u1940-\u1945"
    r"\u19DE-\u19FF\u1A1E-\u1A1F\u1AA0-\u1AA6\u1AA8-\u1AAD\u1B5A-\u1B6A\u1B74-\u1B7E\u1BFC-\u1BFF"
    r"\u1C3B-\u1C3F\u1C7E-\u1C7F\u1CC0-\u1CC7\u1CD3\u1FBD\u1FBF-\u1FC1\u1FCD-\u1FCF\u1FDD-\u1FDF"
    r"\u1FED-\u1FEF\u1FFD-\u205F\u207A-\u207E\u208A-\u208E\u20A0-\u20C0\u2100-\u2101\u2103-\u2106"
    r"\u2108-\u2109\u2114\u2116-\u2118\u211E-\u2123\u2125\u2127\u2129\u212E\u213A-\u213B\u2140-\u2144"
    r"\u214A-\u214D\u214F\u218A-\u244A\u249C-\u24E9\u2500-\u2775\u2794-\u2BFF\u2CE5-\u2CEA\u2CF9-\u2CFC"
    r"\u2CFE-\u2CFF\u2D70\u2E00-\u2E2E\u2E30-\u3004\u3008-\u3020\u3030\u3036-\u3037\u303D-\u303F"
    r"\u309B-\u309C\u30A0\u30FB\u3190-\u3191\u3196-\u319F\u31C0-\u31E3\u3200-\u321E\u322A-\u3247\u3250"
    r"\u3260-\u327F\u328A-\u32B0\u32C0-\u33FF\u4DC0-\u4DFF\uA490-\uA4C6\uA4FE-\uA4FF\uA60D-\uA60F\uA673"
    r"\uA67E\uA6F2-\uA716\uA720-\uA721\uA789-\uA78A\uA78C\uA828-\uA82B\uA836-\uA839\uA874-\uA877"
    r"\uA8CE-\uA8CF\uA8F8-\uA8FA\uA8FC\uA92E-\uA92F\uA95F\uA9C1-\uA9CD\uA9DE-\uA9DF\uAA5C-\uAA5F"
    r"\uAA77-\uAA79\uAADE-\uAADF\uAAF0-\uAAF1\uAB5B\uAB6A-\uAB6B\uABEB\uE000-\uF8FF\uFB29\uFBB2-\uFBC2"
    r"\uFD3E-\uFD4F\uFDCF\uFDFC-\uFE19\uFE30-\uFE6B\uFF01-\uFF0F\uFF1A-\uFF20\uFF3B-\uFF40\uFF5B-\uFF65"
    r"\uFFE0-\uFFFD\U00010100-\U00010102\U00010137-\U0001013F\U00010179-\U00010189\U0001018C-\U000101FC"
    r"\U0001039F\U000103D0\U0001056F\U00010857\U00010877-\U00010878\U0001091F\U0001093F"
    r"\U00010A50-\U00010A58\U00010A7F\U00010AC8\U00010AF0-\U00010AF6\U00010B39-\U00010B3F"
    r"\U00010B99-\U00010B9C\U00010EAD\U00010F55-\U00010F59\U00010F86-\U00010F89\U00011047-\U0001104D"
    r"\U000110BB-\U000110C1\U000110CD\U00011140-\U00011143\U00011174-\U00011175\U000111C5-\U000111C8"
    r"\U000111CD\U000111DB\U000111DD-\U000111DF\U00011238-\U0001123D\U000112A9\U0001144B-\U0001144F"
    r"\U0001145A-\U0001145D\U000114C6\U000115C1-\U000115D7\U00011641-\U00011643\U00011660-\U0001166C"
    r"\U000116B9\U0001173C-\U0001173F\U0001183B\U00011944-\U00011946\U000119E2\U00011A3F-\U00011A46"
    r"\U00011A9A-\U00011A9C\U00011A9E-\U00011AA2\U00011C41-\U00011C45\U00011C70-\U00011C71"
    r"\U00011EF7-\U00011EF8\U00011FD5-\U00011FFF\U00012470-\U00012474\U00012FF1-\U00012FF2"
    r"\U00013430-\U00013438\U00016A6E-\U00016A6F\U00016AF5\U00016B37-\U00016B3F\U00016B44-\U00016B45"
    r"\U00016E97-\U00016E9A\U00016FE2\U0001BC9C\U0001BC9F-\U0001BCA3\U0001CF50-\U0001D164"
    r"\U0001D16A-\U0001D16C\U0001D173-\U0001D17A\U0001D183-\U0001D184\U0001D18C-\U0001D1A9"
    r"\U0001D1AE-\U0001D241\U0001D245\U0001D300-\U0001D356\U0001D6C1\U0001D6DB\U0001D6FB\U0001D715"
    r"\U0001D735\U0001D74F\U0001D76F\U0001D789\U0001D7A9\U0001D7C3\U0001D800-\U0001D9FF"
    r"\U0001DA37-\U0001DA3A\U0001DA6D-\U0001DA74\U0001DA76-\U0001DA83\U0001DA85-\U0001DA8B\U0001E14F"
    r"\U0001E2FF\U0001E95E-\U0001E95F\U0001ECAC\U0001ECB0\U0001ED2E\U0001EEF0-\U0001F0F5"
    r"\U0001F10D-\U0001FBCA\U000F0000-\U0010FFFD"
)
_SPACES = r"\s\u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000\u001C-\u001F"
# Letters no decomposition opens, spelt out
_ONE, _PLAIN = "ıøđłħŧðŋ", "iodlhtdn"

_DROPPED_RE = re.compile(f"[{_DROPPED}]+")
_LATE_RE = re.compile(f"[{_LATE}]+")
_SIGNS_RE = re.compile(f"[{_SIGNS}]+")
_MARKED_RE = re.compile(f"([{_LATIN_GREEK}])[{_MARKS}]+")
_YO_RE = re.compile("\u0435\u0308+")
_BREAKS_RE = re.compile(f"[{_BREAKS}]+")
_GAP_RE = re.compile(f"(^| )[ {_MARKS}]*")
_SPACES_RE = re.compile(f"[{_SPACES}]+")
_PLAIN_OF = str.maketrans(_ONE, _PLAIN)


def _clean(text: str) -> str:
    return _LATE_RE.sub(" ", _DROPPED_RE.sub("", text or ""))


def fold(text: str) -> str:
    """The text's words, one space between them; "" for one that holds none."""
    s = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", _clean(text)).casefold())
    s = _MARKED_RE.sub(r"\1", _SIGNS_RE.sub("", s))
    s = _YO_RE.sub("\u0435", s).translate(_PLAIN_OF)
    s = s.replace("æ", "ae").replace("œ", "oe").replace("þ", "th")
    return _GAP_RE.sub(" ", _BREAKS_RE.sub(" ", unicodedata.normalize("NFC", s))).strip(" ")


def own_text(text: str) -> str:
    """The text itself, its compatibility forms and its spaces folded: what
    names one that holds no word."""
    return _SPACES_RE.sub(" ", unicodedata.normalize("NFKC", _clean(text))).strip(" ")


def compare_key(text: str) -> str:
    return fold(text) or own_text(text)


def _literal(*parts: str) -> str:
    """A long pattern as SQL reads it across lines: adjacent literals."""
    pattern, lines = "".join(parts), []
    while len(pattern) > 100:
        cut = pattern.rfind("\\", 0, 100)     # never inside an escape
        lines.append(pattern[:cut])
        pattern = pattern[cut:]
    return "\n    ".join(f"'{line}'" for line in [*lines, pattern])


# fold() and own_text() as one expression, innermost first as they read. The
# "C" collation keeps a pattern's code points code points; pg_unicode_fast is
# PostgreSQL's own full case folding, no library's.
_SQL = """CREATE OR REPLACE FUNCTION compare_key(text) RETURNS text
  LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS
$$ SELECT coalesce(nullif(btrim(regexp_replace(regexp_replace(normalize(
    replace(replace(replace(translate(regexp_replace(regexp_replace(regexp_replace(
    normalize(casefold(normalize(regexp_replace(regexp_replace($1 COLLATE "C",
    {dropped}, '', 'g'),
    {late}, ' ', 'g'),
    NFKC) COLLATE "pg_unicode_fast"), NFKD) COLLATE "C",
    {signs}, '', 'g'),
    {marked}, '\\1', 'g'),
    '\\u0435\\u0308+', chr(1077), 'g'),
    '{one}', '{plain}'), 'æ', 'ae'), 'œ', 'oe'), 'þ', 'th'),
    NFC) COLLATE "C",
    {breaks}, ' ', 'g'),
    '(^| )[ {marks}]*', ' ', 'g'), ' '), ''),
  btrim(regexp_replace(normalize(regexp_replace(regexp_replace($1 COLLATE "C",
    {dropped}, '', 'g'),
    {late}, ' ', 'g'),
    NFKC) COLLATE "C",
    {spaces}, ' ', 'g'), ' ')) $$;
"""


def sql() -> str:
    """The function's DDL (every name in it is pg_catalog's, so it resolves
    under the restricted search_path a generated column is computed and an
    index built with)."""
    return _SQL.format(
        dropped=_literal("[", _DROPPED, "]+"), late=_literal("[", _LATE, "]+"),
        signs=_literal("[", _SIGNS, "]+"), marked=_literal("([", _LATIN_GREEK, "])[", _MARKS, "]+"),
        breaks=_literal("[", _BREAKS, "]+"), spaces=_literal("[", _SPACES, "]+"), marks=_MARKS,
        one=_ONE, plain=_PLAIN)
