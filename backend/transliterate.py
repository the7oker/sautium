"""Latin transliteration for cross-script fuzzy search.

Symmetric normalization: the same ``latinize()`` runs at write time (filling
``artists.name_latin`` / ``albums.title_latin`` / ``tracks.title_latin``) and at
query time, so a query in any script matches the stored Latin form through
``pg_trgm`` + ``levenshtein``. See ``docs/design/DISCOVERY-SEARCH-ENGINE.md``.

Universal engine = ``anyascii`` (ISC): BGN-phonetic Cyrillic and accent folding.
CJK gets script-dispatched specialists for correct phonetic readings — anyascii
reads CJK ideographs as Chinese, which is wrong for Japanese (美空ひばり →
"meikonghibari" vs cutlet "misora hibari"). The heavy Japanese stack
(fugashi + unidic-lite) is imported lazily, only when kana/kanji actually appear.

Kana-less Han is ambiguous (Chinese vs Japanese can't be told apart without
language context) — we default to pinyin, which always yields a valid reading
(cutlet emits garbage on Chinese: 邓丽君 → "??kun"). Pure-kanji Japanese names
therefore romanize as Chinese here; the CJK multi-form alias layer (phase 0b)
recovers them.
"""
import re

from anyascii import anyascii

# Unicode script ranges for dispatch.
_HANGUL = (0xAC00, 0xD7A3)
_KANA = (0x3040, 0x30FF)
_HAN = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF))

_NONWORD = re.compile(r"[^a-z0-9]+")

# The Japanese tagger is ~50MB and slow to build — construct once, on first use.
# It needs unidic-lite + an mecabrc; where those are absent (notably a launcher
# that pip-installs with --only-binary, under which unidic-lite has no wheel) we
# degrade to anyascii instead of crashing — kanji then read as Chinese (recall,
# not precision), the same 0a limit as kana-less Han. So cutlet is an OPTIONAL
# precision layer (full in Docker; graceful fallback elsewhere).
_cutlet = None
_cutlet_unavailable = False

# The revisions of the reading rules the backfills stamp on what they read
# (backfill_name_latin): a row whose name yields no Latin form — a title of
# punctuation alone — or a Han artist with no alternate reading is read once
# under a rule, and again only when the rule's revision moves. Bump with any
# change to latinize() or latin_alt_forms().
LATIN_RULE_REV = 1
ALT_FORMS_REV = 1


def _has(s: str, lo: int, hi: int) -> bool:
    return any(lo <= ord(c) <= hi for c in s)


def _japanese(s: str) -> str:
    global _cutlet, _cutlet_unavailable
    if _cutlet_unavailable:
        return anyascii(s)
    if _cutlet is None:
        try:
            import cutlet
            _cutlet = cutlet.Cutlet()
        except Exception:
            _cutlet_unavailable = True   # no dictionary / no mecabrc — degrade, don't crash
            return anyascii(s)
    return _cutlet.romaji(s)


def _romanize(s: str) -> str:
    if _has(s, *_HANGUL):
        import koroman
        return koroman.romanize(s)
    if _has(s, *_KANA):
        return _japanese(s)
    if _has(s, *_HAN[0]) or _has(s, *_HAN[1]):
        from pypinyin import lazy_pinyin
        return " ".join(lazy_pinyin(s))
    return anyascii(s)


def latinize(s: str | None) -> str | None:
    """Transliterate a name/title to a lowercase ASCII search form.

    Apostrophes (Cyrillic soft/hard sign romanizations) are dropped in-word so
    "Океан Ельзи" → "okean elzi", not "okean el zi"; every other non-alphanumeric
    run collapses to a single space. Returns ``None`` for blank input so a NULL
    column stays NULL. The identical function must transform the query string at
    search time.
    """
    if not s or not s.strip():
        return None
    out = _romanize(s).lower().replace("'", "").replace("’", "")
    out = _NONWORD.sub(" ", out).strip()
    return out or None


def _clean(s: str) -> str:
    return _NONWORD.sub(" ", s.lower().replace("'", "").replace("’", "")).strip()


def japanese_reader_missing() -> bool:
    """This process tried to build the Japanese reader and could not."""
    return _cutlet_unavailable


def alt_forms_rev() -> int:
    """The alternate-readings rule this process reads under: ALT_FORMS_REV
    with the Japanese reader, 0 without it (every Han name then has none) —
    so a node that gains the dictionary reads its Han artists again."""
    _japanese("")
    return 0 if _cutlet_unavailable else ALT_FORMS_REV


def latin_alt_forms(s: str | None) -> list[str]:
    """Extra Latin readings for names that are genuinely ambiguous across
    languages — currently only kana-less Han (中森明菜 reads Nakamori Akina in
    Japanese but a different Chinese reading). latinize() stores the Chinese
    (pinyin) form; this returns the Japanese (cutlet) reading as an alias so the
    name is findable either way (phase 0b). Empty for everything fuzzy already
    collapses (Cyrillic, accented Latin) and for kana/Hangul (already dispatched
    to their own language). Empty too when cutlet is unavailable (launcher) or
    emits junk on Chinese input ("??kun") or coincides with the pinyin form."""
    if not s or not s.strip():
        return []
    if _has(s, *_HANGUL) or _has(s, *_KANA):
        return []
    if not (_has(s, *_HAN[0]) or _has(s, *_HAN[1])):
        return []
    if _cutlet_unavailable:
        return []
    jp = _japanese(s)                      # may flip _cutlet_unavailable on first miss
    if _cutlet_unavailable or "?" in jp:
        return []
    jp_clean = _clean(jp)
    if not jp_clean or jp_clean == latinize(s):
        return []
    return [jp_clean]
