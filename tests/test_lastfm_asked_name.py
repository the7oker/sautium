"""The name Last.fm is asked (LASTFM-MBID-1, B-407): MusicBrainz spells
names with typographic marks and the canon keeps its spelling, while
Last.fm's canonical page of such an artist is the ASCII one — "Jane’s
Addiction" is a page of 11 050 listeners and no bio, "Jane's Addiction" one
of 1.4 M with a bio (measured 2026-12-11). The ask folds the marks; the
stored name and its identity never see the fold."""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from lastfm import FOLDED_MARKS, asked_name  # noqa: E402
import uuid_utils  # noqa: E402


def test_the_typographic_marks_are_asked_as_last_fms_ascii_ones():
    assert asked_name("Jane’s Addiction") == "Jane's Addiction"
    assert asked_name("Sinéad O’Connor") == "Sinéad O'Connor"
    assert asked_name("John ‘00’ Fleming") == "John '00' Fleming"
    assert asked_name("Tommy ʼ86") == "Tommy '86"
    assert asked_name("Eddie “Flashin” Fowlkes") == 'Eddie "Flashin" Fowlkes'
    assert asked_name("a‐ha") == "a-ha"
    assert asked_name("Jean‑Michel Jarre") == "Jean-Michel Jarre"
    assert asked_name("X‒Press 2 – Live — Now") == "X-Press 2 - Live - Now"
    assert asked_name("And You Will Know Us…") == "And You Will Know Us..."


def test_everything_else_is_asked_as_it_is_stored():
    for name in ("Lil' Jon & The East Side Boyz", "Sigur Rós", "ルートヴィヒ・ヴァン・ベートーヴェン",
                 "Игорь Стравинский", "!!!", "  Padded  ", "Ελένη Καραΐνδρου", "Mötley Crüe"):
        assert asked_name(name) == name


def test_the_fold_is_its_own_fixed_point():
    name = "Jane’s Addiction — “Live” at Lollapalooza ‐ 1991…"
    assert asked_name(asked_name(name)) == asked_name(name)
    assert not set(asked_name(name)) & set(FOLDED_MARKS)


def test_the_fold_never_reaches_identity():
    """An artist's id is uuid5 of uuid_utils.normalize(name), the identity
    rule (IDENTITY_RULE); the fold is not part of it, and the identity
    module never calls it. That normalize already reads the folded and the
    typographic spelling as one is why a similar artist Last.fm names in
    ASCII lands on the typographic artist's row."""
    rule = uuid_utils.IDENTITY_RULE
    for name in ("Jane’s Addiction", "a‐ha", "Eddie “Flashin” Fowlkes", "Lil’ Love"):
        assert uuid_utils.artist_uuid(asked_name(name)) == uuid_utils.artist_uuid(name)
        assert uuid_utils.normalize(asked_name(name)) == uuid_utils.normalize(name)
    assert uuid_utils.IDENTITY_RULE == rule
    source = (BACKEND / "uuid_utils.py").read_text(encoding="utf-8")
    assert "asked_name" not in source and "lastfm" not in source


def test_only_the_last_fm_asks_call_the_fold():
    """The fold is what is sent to Last.fm, never what is stored: no module
    but lastfm.py calls it (the data step reads its marks, FOLDED_MARKS)."""
    callers = set()
    for path in list(BACKEND.rglob("*.py")) + list((ROOT / "desktop").rglob("*.py")) + list(
            (ROOT / "mcp").rglob("*.py")):
        if "asked_name" not in path.read_text(encoding="utf-8", errors="replace"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if called == "asked_name":
                    callers.add(path.relative_to(ROOT).as_posix())
    assert callers == {"backend/lastfm.py"}
