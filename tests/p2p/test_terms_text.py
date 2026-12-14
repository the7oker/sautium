"""The network's terms as one file (desktop/p2p/TERMS.md, TERMS-1): its
bytes are the text whose sha256 the code holds (terms.TEXTS) — the same on
every checkout, a Windows one included, because git never converts them —
and a node whose file is not that text offers no acceptance at all. Pure
logic, but for git, which the round trip runs (skipped without it)."""

import hashlib
import logging
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from desktop.p2p import terms

REPO = Path(__file__).resolve().parents[2]

# Version 1 as the owner approved it (2026-12-14: clause 3 without its
# sentence on commercial licences of the code; clause 5 gives a generated
# record's right under any country's law, no longer one article of
# Ukraine's; clause 11's law and court cover only disputes between a
# participant and the maintainer). A wording change before the version
# ships changes the file, the code's hash and this line together.
V1_SHA256 = "094dfcaa13df51639df2990843a7365d016ebf81fc32abc342d585f0ff7b557d"


def test_the_file_is_the_text_whose_hash_the_code_holds():
    raw = terms.path().read_bytes()
    assert terms.path() == REPO / "desktop" / "p2p" / "TERMS.md"
    assert hashlib.sha256(raw).hexdigest() == terms.TEXTS[terms.current_version()]
    assert terms.current_version() == 1 and terms.TEXTS[1] == V1_SHA256


def test_the_text_names_no_commercial_licence_of_the_code():
    """The code's one licence is the one the preamble names, in each
    language; clause 3 says no more of it than "under its licence"."""
    text = terms.path().read_text(encoding="utf-8")
    assert re.findall(r"\w*commercial\w*", text, re.I) == ["Noncommercial", "Noncommercial"]
    assert "комерці" not in text.lower()


def test_the_bytes_are_lf_utf8_and_end_with_a_line_end():
    raw = terms.path().read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n") and not raw.endswith(b"\n\n")
    raw.decode("utf-8")
    assert not raw.startswith(b"\xef\xbb\xbf")


def test_git_never_converts_the_file():
    lines = (REPO / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "desktop/p2p/TERMS.md -text" in lines


def _git(*args, cwd):
    return subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                           "-c", "init.defaultBranch=main", *args],
                          cwd=cwd, check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="no git")
@pytest.mark.parametrize("attribute, converted", [("desktop/p2p/TERMS.md -text\n", False), ("", True)])
def test_a_crlf_checkout_keeps_the_bytes(tmp_path, attribute, converted):
    """A Windows checkout, as git makes one with autocrlf (MinGit's and Git
    for Windows' default): the file comes out byte for byte with the
    attribute, and without it — the control — with CRLF line ends."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    (origin / "desktop" / "p2p").mkdir(parents=True)
    raw = terms.path().read_bytes()
    (origin / "desktop" / "p2p" / "TERMS.md").write_bytes(raw)
    (origin / ".gitattributes").write_text(attribute, encoding="utf-8")
    _git("init", "-q", ".", cwd=origin)
    _git("add", "-A", cwd=origin)
    _git("commit", "-q", "-m", "terms", cwd=origin)
    _git("-c", "core.autocrlf=true", "-c", "core.eol=crlf", "clone", "-q",
         "--config", "core.autocrlf=true", "--config", "core.eol=crlf",
         str(origin), str(clone), cwd=tmp_path)
    out = (clone / "desktop" / "p2p" / "TERMS.md").read_bytes()
    if converted:
        assert b"\r\n" in out and out != raw
    else:
        assert out == raw
        assert hashlib.sha256(out).hexdigest() == terms.TEXTS[1]


def test_each_language_is_a_section_english_first():
    shown = terms.current_text()
    assert shown["version"] == 1 and shown["sha256"] == terms.TEXTS[1]
    en, uk = shown["languages"]
    assert (en["code"], en["name"], uk["code"], uk["name"]) == ("en", "English", "uk", "Українська")
    assert en["title"] == "Sautium network data terms — version 1"
    assert uk["title"] == "Умови даних мережі Sautium — версія 1"
    # clause 13: two languages, the English prevailing — said in both
    assert "English" in en["body"] and "англійськ" in uk["body"]
    assert not en["body"].startswith("#") and "# " not in en["body"].splitlines()[0]


def test_a_file_with_more_or_fewer_sections_is_no_text():
    assert terms.sections("# One\n\nbody\n") is None
    assert terms.sections("# One\n\na\n# Two\n\nb\n# Three\n\nc\n") is None


@pytest.mark.parametrize("spoil", ["changed", "missing", "folder"])
def test_a_node_whose_file_is_not_the_text_offers_nothing(tmp_path, monkeypatch, caplog, spoil):
    """A changed byte, no file, or a folder in its place (what Docker
    Desktop makes of a missing bind source): no text, said at error."""
    where = tmp_path / "TERMS.md"
    raw = terms.path().read_bytes()
    if spoil == "changed":
        where.write_bytes(raw.replace(b"version 1", b"version I", 1))
    elif spoil == "folder":
        where.mkdir()
    monkeypatch.setattr(terms, "path", lambda: where)
    monkeypatch.setattr(terms, "_wrong", None)
    with caplog.at_level(logging.ERROR, logger="desktop.p2p.terms"):
        assert terms.current_text() is None
        assert terms.current_text() is None
    # said once, not at every page's connect
    assert caplog.text.count("no acceptance is offered") == 1
    # read right again, a later fault is said again
    monkeypatch.setattr(terms, "path", lambda: Path(terms.__file__).with_name(terms.FILE_NAME))
    assert terms.current_text() is not None
    monkeypatch.setattr(terms, "path", lambda: where)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="desktop.p2p.terms"):
        assert terms.current_text() is None
    assert caplog.text.count("no acceptance is offered") == 1
