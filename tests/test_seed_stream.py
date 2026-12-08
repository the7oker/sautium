"""The seed bundle read as a stream (SEED-MEM-1): the walker
(seed_import._walk) gives what json.load gives — the head, the structural
half, each category's batches and its items in order — for any key order,
any escape and any character, whatever the buffer's size; a bundle cut short
or broken is refused by its first pass, the byte named, before any of it is
handed on. The real seed v4 bundle is compared too, where its file is here
(SAUTIUM_SEED_BUNDLE, or the node's seed_dir)."""

import gzip
import json
import os
from pathlib import Path

import pytest

import backend.seed_import as seed_import

CATEGORIES = ("segments", "audio_features", "instruments", "track_mbids")


def _write(path: Path, text: str) -> Path:
    with gzip.open(path, "wb") as gz:
        gz.write(text.encode("utf-8"))
    return path


def _streamed(path: Path, size: int) -> dict:
    """{category: items} as pass 2 hands them on, `size` at a time."""
    out: dict = {}
    for category, items in seed_import._analysis_chunks(path, CATEGORIES, size):
        assert 0 < len(items) <= size
        out.setdefault(category, []).extend(items)
    return out


def _assert_equal_to_json_load(path: Path, size: int) -> None:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        whole = json.load(fh)
    head = seed_import._read_head(path)
    for key, value in whole.items():
        if key != "analysis":
            assert head[key] == value, key
    assert set(head["analysis"]) == set(whole["analysis"])
    for category, envelope in whole["analysis"].items():
        assert head["analysis"][category] == {"batches": envelope["batches"],
                                              "items": len(envelope["items"])}
    streamed = _streamed(path, size)
    assert streamed == {c: e["items"] for c, e in whole["analysis"].items()
                        if c in CATEGORIES and e["items"]}


def _bundle() -> dict:
    """A bundle of the exporter's shape whose values hold what JSON escapes:
    quotes, backslashes, control characters, non-ASCII, a character beyond
    the BMP (a surrogate pair when escaped), objects and arrays nested in
    items, numbers of every form."""
    odd = 'quote " backslash \\ slash / tab \t newline \n bell \x07 é ß 日本 𝄞 Ω'
    items = [{"track_uuid": f"t{i}", "provenance": {"chromaprint": f"AQA{i}", "duration_seconds": 95.5},
              "segments": [{"i": j, "v": "QUJD" * j, "proof": [[odd, j], {"k": [1, -2.5e-3, None]}]}
                           for j in range(3)],
              "title": odd * (i % 3), "flags": [True, False, None, 0, -0.0, 1e300]}
             for i in range(23)]
    return {
        "format": "sautium-seed", "version": 4, "identity_rule": 2, "ratio": 1.5e-3, "size": -2.25E+12,
        "manifest": [{"rank": 1, "title": odd}],
        "structural": {"albums": [{"id": "a", "title": odd}], "tracks": [], "seed_picks": [{"album_id": "a"}]},
        "analysis": {
            "segments": {"category": "segments", "batches": {"r": {"note": odd}}, "items": items, "weight": 2.5e1},
            "audio_features": {"category": "audio_features", "batches": {}, "items": items[:5]},
            "instruments": {"category": "instruments", "batches": {}, "items": []},
        },
    }


@pytest.mark.parametrize("read_chars", [1, 3, 7, 4096, 1 << 20])
@pytest.mark.parametrize("ascii_only", [True, False], ids=["escaped", "utf8"])
@pytest.mark.parametrize("order", ["sorted", "as built", "reversed"])
def test_the_walker_gives_what_json_load_gives(tmp_path, monkeypatch, read_chars, ascii_only, order):
    """Every buffer size down to one byte (a character's bytes, an escape, a
    number, a member's name split across reads), both encodings, any key
    order (the exporter sorts; the reader does not rely on it)."""
    monkeypatch.setattr(seed_import, "_READ_CHARS", read_chars)
    bundle = _bundle()
    if order == "reversed":
        bundle = {k: bundle[k] for k in reversed(list(bundle))}
        bundle["analysis"] = {c: {k: e[k] for k in reversed(list(e))}
                              for c, e in reversed(list(bundle["analysis"].items()))}
    text = json.dumps(bundle, sort_keys=order == "sorted", ensure_ascii=ascii_only,
                      indent=None if read_chars > 7 else 1)
    path = _write(tmp_path / "b.json.gz", text)
    for size in (1, 4, 50):
        _assert_equal_to_json_load(path, size)


def test_a_category_not_asked_for_is_read_past(tmp_path):
    path = _write(tmp_path / "b.json.gz", json.dumps(_bundle()))
    got = list(seed_import._analysis_chunks(path, {"audio_features"}, 2))
    assert [c for c, _ in got] == ["audio_features"] * 3
    assert [i["track_uuid"] for _, items in got for i in items] == [f"t{i}" for i in range(5)]


def _byte(text: str, char_index: int) -> int:
    return len(text[:char_index].encode("utf-8"))


@pytest.mark.parametrize("read_chars", [5, 1 << 20])
@pytest.mark.parametrize("cut, at", [
    (lambda t: t.index('"provenance"', t.index('"track_uuid": "t3"')), lambda t, c: c),
    (lambda t: t.index('"track_uuid": "t3"') + 9, lambda t, c: t.index('"track_uuid": "t3"')),
], ids=["between members", "inside a string"])
def test_a_bundle_cut_short_is_refused_by_the_first_pass(tmp_path, monkeypatch, read_chars, cut, at):
    """Cut inside an item of the first category's list: the first pass
    refuses it — nothing of it was handed on, no category taken whole —
    naming the byte where the text ends, or where the string it ends in
    began."""
    monkeypatch.setattr(seed_import, "_READ_CHARS", read_chars)
    text = json.dumps(_bundle(), ensure_ascii=False)
    end = cut(text)
    path = _write(tmp_path / "b.json.gz", text[:end])
    with pytest.raises(seed_import.BundleError, match=rf"at byte {_byte(text, at(text, end))}$"):
        seed_import._read_head(path)
    with pytest.raises(seed_import.BundleError):
        next(seed_import._analysis_chunks(path, CATEGORIES, 50))


def test_a_gzip_stream_cut_short_is_refused(tmp_path):
    path = _write(tmp_path / "b.json.gz", json.dumps(_bundle()))
    raw = path.read_bytes()
    path.write_bytes(raw[:len(raw) // 2])
    with pytest.raises(seed_import.BundleError, match="gzip stream breaks after byte"):
        seed_import._read_head(path)


@pytest.mark.parametrize("read_chars", [3, 1 << 20])
@pytest.mark.parametrize("broken, found", [
    (lambda t: t.replace('"duration_seconds": 95.5', '"duration_seconds": 95.5.', 1), '"duration_seconds": 95.5'),
    (lambda t: t.replace('"identity_rule": 2', '"identity_rule": 2 2', 1), '"identity_rule": 2'),
    (lambda t: t.replace('"category": "segments"', '"category" "segments"', 1), '"category"'),
    (lambda t: t.replace('{"track_uuid": "t7"', '{track_uuid: "t7"', 1), '{track_uuid'),
], ids=["a number", "a member", "a colon", "a name"])
def test_a_broken_bundle_is_refused_where_it_breaks(tmp_path, monkeypatch, read_chars, broken, found):
    """A byte out of place, in the head or deep in an item: refused at the
    byte where the text stops being JSON, whatever the buffer."""
    monkeypatch.setattr(seed_import, "_READ_CHARS", read_chars)
    text = broken(json.dumps(_bundle(), ensure_ascii=False))
    path = _write(tmp_path / "b.json.gz", text)
    with pytest.raises(seed_import.BundleError) as refused:
        seed_import._read_head(path)
    at = int(str(refused.value).rsplit("at byte ", 1)[1].split()[0].rstrip(":,"))
    start = _byte(text, text.index(found))
    assert start <= at <= start + len(found.encode("utf-8")) + 2, (str(refused.value), start)


def test_text_after_the_bundle_is_refused(tmp_path):
    text = json.dumps(_bundle()) + " {}"
    path = _write(tmp_path / "b.json.gz", text)
    with pytest.raises(seed_import.BundleError, match=rf"goes on after its end, at byte {len(text) - 2}"):
        seed_import._read_head(path)


def test_a_bundle_not_utf8_is_refused(tmp_path):
    path = tmp_path / "b.json.gz"
    with gzip.open(path, "wb") as gz:
        gz.write(b'{"format": "\xff"}')
    with pytest.raises(seed_import.BundleError, match="not UTF-8 at byte 12"):
        seed_import._read_head(path)


def _real_bundle() -> Path | None:
    named = os.environ.get("SAUTIUM_SEED_BUNDLE")
    if named:
        return Path(named)
    info = seed_import.bundle_info()
    path = seed_import.bundle_path(info) if info else None
    return path if path is not None and path.exists() else None


def test_the_published_seed_reads_as_json_load_reads_it():
    """Seed v4 as published (its digest checked): every chunk the walker
    yields, concatenated, is json.load's list, category by category; the
    head, the structural half and the batches alike."""
    path = _real_bundle()
    if path is None:
        pytest.skip("the seed bundle is not on this machine (SAUTIUM_SEED_BUNDLE)")
    info = seed_import.bundle_info()
    if path.name == f"seed_v{info['version']}.json.gz":
        assert seed_import._sha256(path) == info["sha256"]
    _assert_equal_to_json_load(path, seed_import.CHUNK_TRACKS)
