"""The share export file (backend/share.py): JSON lines under a signed
digest. Round trip, and every defect that must be refused before anything
is applied — a cut file, an edited byte, a foreign signature, a stranger's
format or identity rule. The database half runs as the two-node acceptance
(Docker export → launcher import)."""

import gzip
import io
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

share = pytest.importorskip("share")
ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")

KEY = ed25519.Ed25519PrivateKey.generate()
PUB = KEY.public_key().public_bytes_raw().hex()
HEADER = {"exporter": {"pubkey": PUB, "username": "vale", "created_at": "2026-09-14T00:00:00Z"},
          "scope": {"kind": "owned"}}
ROWS = [{"id": f"{i:032x}", "name": f"artist {i}"} for i in range(1234)]
ENVELOPE = {"category": "track_mbids", "items": [{"track_uuid": "t", "recording_mbid": "r"}],
            "batches": {"root": {"worker_date": "2026-09-14T00:00:00Z"}}}
SUMMARY = {"albums": 3, "tracks": 30, "artists": 5, "analysed_tracks": 12, "items": {"track_mbids": 1}}


def _write(path, sign=KEY.sign, header=HEADER, tail=True):
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        w = share.ExportWriter(fp, header, sign)
        w.section("artists", ROWS)
        w.section("tracks", [])
        w.envelope("track_mbids", ENVELOPE)
        if tail:
            w.finish(SUMMARY)
    return path


def _pack(path, *lines):
    """A file of these sections and envelopes, signed as any key signs one."""
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        w = share.ExportWriter(fp, HEADER, KEY.sign)
        for name, body in lines:
            (w.section if isinstance(body, list) else w.envelope)(name, body)
        w.finish(SUMMARY)
    return path


def test_round_trip_lines_and_chunking(tmp_path):
    path = _write(tmp_path / "x.jsonl.gz")
    lines = list(share.read_export(path))
    header, body, summary = lines[0], lines[1:-1], lines[-1]
    assert header["format"] == share.FORMAT and header["version"] == share.VERSION
    assert header["identity_rule"] == share.IDENTITY_RULE
    assert header["exporter"]["pubkey"] == PUB and header["scope"] == {"kind": "owned"}
    sections = [(o["section"], len(o["rows"])) for o in body if "section" in o]
    assert sections == [("artists", 500), ("artists", 500), ("artists", 234), ("tracks", 0)]
    assert [r for o in body if o.get("section") == "artists" for r in o["rows"]] == ROWS
    env = [o for o in body if "envelope" in o]
    assert env == [{"envelope": "track_mbids", "data": ENVELOPE}]
    assert summary == {"summary": SUMMARY}
    info = share.verify_export(path)
    assert info["summary"] == SUMMARY and info["header"]["exporter"]["username"] == "vale"


def _rewrite(path, mutate):
    raw = gzip.open(path, "rb").read()
    with gzip.open(path, "wb") as fp:
        fp.write(mutate(raw))


def test_truncated_file_is_refused(tmp_path):
    path = _write(tmp_path / "x.jsonl.gz", tail=False)
    with pytest.raises(share.ShareError, match="truncated"):
        list(share.read_export(path))
    path2 = _write(tmp_path / "y.jsonl.gz")
    _rewrite(path2, lambda raw: raw[:raw.rindex(b'{"end"')])     # trailer cut off
    with pytest.raises(share.ShareError, match="truncated"):
        share.verify_export(path2)


def test_edited_byte_is_refused(tmp_path):
    path = _write(tmp_path / "x.jsonl.gz")

    def flip(raw):
        i = raw.index(b"artist 7")
        return raw[:i] + b"artist 8" + raw[i + 8:]
    _rewrite(path, flip)
    with pytest.raises(share.ShareError, match="edited or damaged"):
        share.verify_export(path)


def test_foreign_signature_is_refused(tmp_path):
    other = ed25519.Ed25519PrivateKey.generate()
    path = _write(tmp_path / "x.jsonl.gz", sign=other.sign)     # header still names KEY
    with pytest.raises(share.ShareError, match="signature"):
        share.verify_export(path)


def test_header_defects_are_refused(tmp_path):
    path = _write(tmp_path / "x.jsonl.gz")
    _rewrite(path, lambda raw: raw.replace(b'"format":"sautium-export"', b'"format":"something"'))
    with pytest.raises(share.ShareError, match="not a Sautium export"):
        list(share.read_export(path))
    path = _write(tmp_path / "y.jsonl.gz")
    _rewrite(path, lambda raw: raw.replace(
        f'"identity_rule":{share.IDENTITY_RULE}'.encode(), f'"identity_rule":{share.IDENTITY_RULE + 1}'.encode(), 1))
    with pytest.raises(share.ShareError, match="identity rule"):
        list(share.read_export(path))
    with pytest.raises(share.ShareError):
        list(share.read_export(_write(tmp_path / "z.jsonl.gz", header={"scope": {}})))   # no exporter key


def test_data_after_trailer_is_refused(tmp_path):
    path = _write(tmp_path / "x.jsonl.gz")
    _rewrite(path, lambda raw: raw + b'{"section":"tracks","rows":[]}\n')
    with pytest.raises(share.ShareError, match="after the trailer"):
        list(share.read_export(path))


def test_export_filename():
    from datetime import datetime, timezone
    when = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
    assert share.export_filename("ab" * 32, when) == "sautium-export-abababababab-2026-09-14.jsonl.gz"


def test_keep_existing_filters_rows_and_items_by_local_entities():
    have = {"artists": {"a1"}, "albums": {"b1"}, "tracks": {"t1"}}
    rows = [{"album_id": "b1", "track_id": "t1"}, {"album_id": "b1", "track_id": "t9"},
            {"album_id": "b9", "track_id": "t1"}]
    assert share.keep_existing(share._ROW_REFS["album_tracks"], rows, have) == [rows[0]]
    assert share.keep_existing(share._ROW_REFS["album_descriptions"],
                               [{"album_id": "b1"}, {"album_id": "b2"}], have) == [{"album_id": "b1"}]
    assert share.keep_existing(share._ITEM_REFS["segments"],
                               [{"track_uuid": "t1"}, {"track_uuid": "t2"}], have) == [{"track_uuid": "t1"}]
    assert share.keep_existing(share._ITEM_REFS["track_mbids"],
                               [{"track_uuid": "t9", "recording_mbid": "r"}], have) == []
    # every structural link table and every category has a reference rule
    assert set(share._ROW_REFS) >= {"album_tracks", "track_artists", "album_artists",
                                    "artist_mbids", "album_genres", "album_descriptions"}
    assert set(share._ITEM_REFS) == {"segments", "audio_features", "instruments", "track_mbids"}


def test_a_line_and_the_rows_of_a_file_have_a_bound(tmp_path, monkeypatch):
    """A line of a file is read up to a bound and its structural rows up to
    another, whoever signed it; the rest is refused unread."""
    monkeypatch.setattr(share, "LINE_MAX_BYTES", 100_000)
    path = _pack(tmp_path / "long.jsonl.gz", ("albums", [{"id": "a", "title": "x" * 5_000_000}]))
    assert path.stat().st_size < 10_000
    asked = []
    class Gzip(gzip.GzipFile):
        def readline(self, size=-1):
            line = super().readline(size)
            asked.append(len(line))
            return line
    monkeypatch.setattr(share.gzip, "open", lambda p, mode: Gzip(p, mode))
    with pytest.raises(share.ShareError, match="longer than Sautium reads"):
        share.verify_export(path)
    assert max(asked) == 100_001
    monkeypatch.undo()
    monkeypatch.setattr(share, "ROWS_MAX", 1_000)
    with pytest.raises(share.ShareError, match="more rows than Sautium imports"):
        share.verify_export(_write(tmp_path / "rows.jsonl.gz"))


def test_what_the_first_pass_keeps_of_a_row_has_a_bound(tmp_path, monkeypatch):
    """No name longer than its column takes is kept, no id longer than a uuid
    is read, and a line of many small values is not parsed."""
    from uuid_utils import album_uuid, artist_uuid
    longest, longer = "x" * share.NAME_MAX, "x" * (share.NAME_MAX + 1)
    names = share._Names()
    names.read("artists", [{"id": str(artist_uuid(n)), "name": n} for n in ("Sade", longest, longer)])
    names.read("albums", [{"id": str(album_uuid(t, "Sade")), "title": t} for t in (longest, longer)])
    names.read("album_artists", [{"album_id": str(album_uuid(t, "Sade")), "artist_id": str(artist_uuid("Sade")),
                                  "role": "primary"} for t in (longest, longer)])
    assert set(names._artists.values()) == {"Sade", longest}
    assert [said for said in names._minted["albums"].values()] == [(longest, False), None]
    assert names.misnamed() == {"artists": {str(artist_uuid(longer))}, "albums": {str(album_uuid(longer, "Sade"))},
                                "tracks": set(), "genres": set()}
    for section, row in (("artists", {"id": "a" * 37, "name": "Sade"}), ("tracks", {"title": "Paradise"}),
                         ("genres", {"id": ["a"], "name": "Soul"})):
        with pytest.raises(share.ShareError, match="no id Sautium makes"):
            share.verify_export(_pack(tmp_path / "ids.jsonl.gz", (section, [row])))
    monkeypatch.setattr(share, "LINE_MAX_VALUES", 1_000)
    with pytest.raises(share.ShareError, match="longer than Sautium reads"):
        share.verify_export(_pack(tmp_path / "many.jsonl.gz", ("track_mbids", {"items": [{}] * 600})))


def test_an_album_of_several_artists_may_be_made_with_their_names_as_one():
    from uuid_utils import album_uuid, artist_uuid
    ids = {n: str(artist_uuid(n)) for n in ("Robert Plant", "Alison Krauss", "Sade", "Seal")}
    credits = {"Robert Plant & Alison Krauss": 2, "Alison Krauss and Robert Plant": 2, "Robert Plant / Sade": 2,
               "Sade, Alison Krauss and Robert Plant": 3, "Robert Plant, Sade & Alison Krauss": 3,
               "Robert Plant with Alison Krauss": 2, "Robert Plant, Sade, Alison Krauss, Seal": 4}
    names = share._Names()
    names.read("artists", [{"id": uid, "name": n} for n, uid in ids.items()])
    albums = {credit: str(album_uuid("Together", credit)) for credit in credits}
    names.read("albums", [{"id": uid, "title": "Together"} for uid in albums.values()])
    names.read("album_artists", [{"album_id": albums[credit], "artist_id": uid, "role": "primary"}
                                 for credit in credits for n, uid in ids.items() if n in credit])
    # neither a word this rule does not know nor a crowd is guessed at
    assert names.misnamed()["albums"] == {albums["Robert Plant with Alison Krauss"],
                                          albums["Robert Plant, Sade, Alison Krauss, Seal"]}


def test_a_kind_no_node_writes_is_misnamed():
    """`"false"` is true to Python and false to PostgreSQL."""
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    sade = str(artist_uuid("Sade"))
    album, song = str(album_uuid("x", "Sade", True)), str(track_uuid("Paradise", "Sade"))
    def wrong(section, row):
        names = share._Names()
        names.read("artists", [{"id": sade, "name": "Sade"}])
        names.read(section, [row])
        key = {"albums": "album", "tracks": "track"}[section]
        names.read(f"{key}_artists", [{f"{key}_id": row["id"], "artist_id": sade, "role": "primary"}])
        return names.misnamed()[section]
    assert [bool(wrong("albums", {"id": album, "title": "Singles", "loose": k})) for k in (True, "false", "true", 1)] == [
        False, True, True, True]
    assert [bool(wrong("tracks", {"id": song, "title": "Paradise", "occurrence": k})) for k in (1, None, 0, True, "1")] == [
        False, False, True, True, True]


def test_a_category_is_written_in_lines_of_a_bound_whole_records_each(tmp_path, monkeypatch):
    items = [{"track_uuid": f"t{i}", "segments": ["\u0434" * 100]} for i in range(9)]
    data = {"category": "segments", "items": items, "batches": {"root": 1}, "authors": {"key": 2}}
    weight = len(share._json_line(items[0]).encode())
    monkeypatch.setattr(share, "LINE_BYTES", 2 * weight)
    big = {**items[0], "track_uuid": "big", "segments": ["x" * 3 * weight]}
    path = _pack(tmp_path / "x.jsonl.gz", ("segments", {**data, "items": [*items[:3], big, *items[3:]]}),
                 ("track_mbids", ENVELOPE))
    envelopes = [o for o in share.read_export(path) if "envelope" in o]
    assert [[i["track_uuid"] for i in e["data"]["items"]] for e in envelopes] == [
        ["t0", "t1"], ["t2"], ["big"], ["t3", "t4"], ["t5", "t6"], ["t7", "t8"], ["t"]]
    assert all({**e["data"], "items": 0} == {**data, "items": 0} for e in envelopes[:-1])


def test_an_id_that_is_not_its_names_is_misnamed(tmp_path):
    from uuid_utils import album_uuid, artist_uuid, genre_uuid, track_uuid
    sade, other = str(artist_uuid("Sade")), str(artist_uuid("Miles Davis"))
    song, again, live = (str(track_uuid("Smooth Operator", "Sade", n)) for n in (1, 2, 3))
    life, loose, duo = str(album_uuid("Diamond Life", "Sade")), str(album_uuid("Singles", "Sade", True)), "d" * 36
    wrong, retold = str(track_uuid("Paranoid", "Sade")), str(track_uuid("Jezebel", "Sade"))
    credit = lambda key, uid, artist, role="primary": {key: uid, "artist_id": artist, "role": role}
    path = _pack(
        tmp_path / "x.jsonl.gz",
        ("artists", [{"id": sade, "name": "SADE"}, {"id": other, "name": "Portishead"}, {"id": "x", "name": 5}]),
        ("albums", [{"id": life, "title": "Diamond life!"}, {"id": loose, "title": "Singles", "loose": True},
                    {"id": duo, "title": "Duets"}]),
        ("tracks", [{"id": song, "title": "Smooth Operator"}, {"id": again, "title": "Smooth Operator", "occurrence": 2},
                    {"id": live, "title": "Smooth Operator", "occurrence": 1},
                    {"id": wrong, "title": "War Pigs"}, {"id": retold, "title": "Something Else"},
                    {"id": retold, "title": "Jezebel"}]),
        ("track_artists", [credit("track_id", t, sade) for t in (song, again, live, wrong, retold)]),
        ("album_artists", [credit("album_id", life, sade), credit("album_id", loose, sade),
                           credit("album_id", duo, sade), credit("album_id", duo, other)]),
        ("genres", [{"id": str(genre_uuid("Soul")), "name": "soul"}, {"id": "g", "name": "Rock"}]))
    assert share.verify_export(path)["misnamed"] == {
        "artists": {other, "x"}, "albums": {duo}, "tracks": {live, wrong, retold}, "genres": {"g"}}
    # what names one of them goes with it
    misnamed = {"albums": {duo}, "tracks": {wrong}, "genres": {"g"}}
    drop = share.drop_misnamed
    assert drop("albums", [{"id": duo}, {"id": life}], misnamed) == [{"id": life}]
    assert drop("album_tracks", [{"album_id": life, "track_id": wrong}], misnamed) == []
    assert drop("album_genres", [{"album_id": life, "genre_id": "g"}], misnamed) == []
    assert drop("segments", [{"track_uuid": wrong}, {"track_uuid": song}], misnamed) == [{"track_uuid": song}]
