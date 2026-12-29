"""The project's mirror of the MusicBrainz dump (worker/mirror.js, DB-MIRROR-1)
under mirror_worker_harness.mjs: how it copies, what it offers, what it serves;
and the node's own client (backend/mb_dump_load.py) loading from it. Which
version a node takes and from whom is tests/test_mb_mirror.py's.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
HARNESS = Path(__file__).with_name("mirror_worker_harness.mjs")
BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
V1, V2, V3 = "20261212-002230", "20261219-002220", "20261226-002605"


def _saw(scenario):
    ran = subprocess.run(["node", str(HARNESS), "--scenario", scenario], capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr[-3000:]
    return json.loads(ran.stdout)


# ── the copy ─────────────────────────────────────────────────────────────────

def test_a_copy_is_offered_once_it_is_whole_and_checked():
    r = _saw("copy")
    assert r["run"]["error"] is None and r["before"] == 404 and r["latest"] == f"{V1}\n"
    moved = r["run"]["steps"].index("the pointer moves")
    assert r["offered"] == [404] * moved + [200] * (len(r["offered"]) - moved)
    assert all(r["run"]["steps"].index(f"{a}: check") < moved for a in ("mbdump.tar.bz2", "mbdump-derived.tar.bz2"))
    assert r["sizes"]["mbdump.tar.bz2"] == r["core"] and r["uploads"] == 0
    # A part at a time, each once, and nothing but the two archives and what vouches for them
    asked = [(a["path"], a.get("range")) for a in r["asked"]]
    assert len(set(asked)) == len(asked)
    assert {p.split("/")[-1] for p, _ in asked} == {"LATEST", "SHA256SUMS", "SHA256SUMS.asc", "mbdump.tar.bz2",
                                                   "mbdump-derived.tar.bz2"}


def test_what_lies_there_is_read_back_a_part_at_a_time():
    """An isolate has 128 MB, and the first real copy fell at the whole archive in one pipe (2026-12-27)."""
    r = _saw("copy")
    assert r["mostRead"] == r["part"] < r["core"]
    parts = [s for s in r["run"]["steps"] if s.startswith("mbdump.tar.bz2: read back")]
    assert parts == [f"mbdump.tar.bz2: read back {i} of 4" for i in range(1, 5)]


def test_the_sum_is_right_wherever_an_archive_ends():
    seen = _saw("every_tail")
    assert len(seen) == 14
    for size, end in seen.items():
        assert end == [None, int(size)], size


def test_a_part_read_back_short_is_read_again():
    r = _saw("read_back_short")
    assert (r["error"], r["version"]) == (None, V1)
    assert r["waits"] == [f"mbdump-derived.tar.bz2: read back {i} of 2" for i in (1, 2)] + [
        f"mbdump.tar.bz2: read back {i} of 4" for i in range(1, 5)]


def test_a_copy_cut_at_any_step_goes_on_and_ends_the_same():
    """The harness holds, after every step, that what the pointer names is whole and MetaBrainz's."""
    r = _saw("interrupted")
    assert len(r["seen"]) == 2 * len(r["names"]) >= 36
    for at, end in r["seen"].items():
        assert (end["restarts"], end["error"], end["version"], end["previous"]) == (1, None, V2, None), at
        assert end["folders"] == [f"{V2}/{end['id']}"], at


def test_a_server_that_refuses_breaks_off_or_gives_another_range_is_asked_again():
    waits = {"503": 22, "drop": 18, "whole": 16, "short": 12, "404": 2}
    for how, end in _saw("every_ask_fails").items():
        assert (end["error"], end["version"], end["waits"]) == (None, V1, waits.pop(how)), how
    assert not waits


def test_the_pointer_never_moves_to_what_is_not_metabrainzs():
    for what, end in _saw("not_metabrainzs").items():
        assert end["error"] and end["version"] == V1 and end["served"] == 200, what
        assert len(end["folders"]) == 1 and end["folders"][0].startswith(V1) and end["uploads"] == 0, what
        assert end["tries"] == (12 if what == "down for good" else 0), what     # what is wrong for good is not asked again
        assert end["next"] == V3, what                                          # the next week's copy is made


def test_a_week_later_the_one_before_is_read_for_a_day_and_goes():
    r = _saw("a_week_later")
    assert r["again"] == r["back"] == ["the newest version"] and r["askedAgain"] == ["LATEST"]  # held already, or older
    assert r["error"] is None and r["meanwhile"] == [206, 206] and r["after"] == [404, 206]
    assert r["folders"] == [f"{V2}/{r['id']}"] and r["previous"] is None


def test_two_copies_at_once_end_with_one_whole_version():
    for what, end in _saw("two_at_once").items():
        assert end["errors"] == [None, None] and end["previous"] is None, what
        assert end["version"] == (V2 if what.startswith("the same") else V3), what
        assert len(end["folders"]) == 1 and end["folders"][0].split("/")[1] in end["ids"], what


def test_a_pointer_another_copy_moved_meanwhile_is_read_again_and_never_goes_back():
    r = _saw("raced")
    for at, step in {"first": "the pointer moves", "1": "the pointer moves", "2": "the version before is removed"}.items():
        assert r[at]["errors"] == [None, None] and r[at]["waits"] == [step], at
        assert r[at]["version"] == V3 and r[at]["previous"] is None and r[at]["folders"] == [f"{V3}/{r[at]['other']}"], at


def test_what_a_copy_ended_by_hand_left_goes_with_the_next():
    r = _saw("left_behind")
    assert r["error"] is None and r["folders"] == [f"{V1}/{r['id']}", f"{V1}/running"]


def test_a_copy_whose_archive_was_swept_meanwhile_is_not_offered():
    r = _saw("swept_from_under")
    assert "is there no more" in r["error"] and r["version"] == V1


# ── what it serves ───────────────────────────────────────────────────────────

def test_ranges_are_answered_as_a_resume_needs_them():
    r = _saw("served")
    size, ranged = r["size"], r["ranged"]
    assert all(a["right"] for a in ranged.values())
    for asked, (first, last) in {"bytes=0-": (0, size - 1), "bytes=100-": (100, size - 1), "bytes=100-199": (100, 199),
                                 "bytes=0-0": (0, 0), "bytes=-100": (size - 100, size - 1), f"bytes=-{size * 2}": (0, size - 1),
                                 f"bytes={size - 1}-": (size - 1, size - 1), f"bytes=3000-{size * 2}": (3000, size - 1)}.items():
        assert (ranged[asked]["status"], ranged[asked]["range"], ranged[asked]["length"]) == \
            (206, f"bytes {first}-{last}/{size}", str(last - first + 1)), asked
    for past in (f"bytes={size}-", "bytes=-0"):
        assert (ranged[past]["status"], ranged[past]["range"]) == (416, f"bytes */{size}"), past
    for none in ("null", "bytes=-", "bytes=200-100", "bytes=0-1,5-6", "items=0-5", "bytes=x-"):
        assert (ranged[none]["status"], ranged[none]["length"]) == (200, str(size)), none
    assert r["ifRange"] == [206, 200, 200] and r["ranges"] == "bytes" and r["type"] == "application/octet-stream"
    assert r["head"] == {"status": 200, "length": str(size), "body": 0}


def test_nothing_else_is_served_and_nothing_is_read_for_it():
    r = _saw("served")
    assert set(r["nothing"].values()) == {404} and r["readsForNothing"] == 0 and r["otherVersion"] == 404
    assert set(r["methods"].values()) == {405}


def test_each_archive_names_its_licence_and_the_notice_says_whose_it_is():
    r = _saw("served")
    assert "publicdomain/zero/1.0" in r["links"]["mbdump.tar.bz2"]
    assert "by-nc-sa/3.0" in r["links"]["mbdump-derived.tar.bz2"] and r["links"]["SHA256SUMS"] is None
    for word in ("MetaBrainz Foundation", "unmodified", "free of charge", "not connected with MetaBrainz", "CC0", "CC BY-NC-SA 3.0"):
        assert word in r["notice"]


def test_an_address_past_its_share_costs_no_read():
    r = _saw("brake")
    assert r["one"] == [200, 200, 429, 429] and r["reads"] == 2 and r["after"] == "60"
    assert r["home"] == [200, 200, 429, 429] and r["neighbour"] == 200         # an IPv6 network is one address


def test_no_word_of_who_asked_is_kept():
    import tomllib
    conf = tomllib.loads((HARNESS.parents[2] / "worker" / "mirror.toml").read_text())
    seen = conf["observability"]
    assert not (seen["enabled"] or seen["logs"]["enabled"] or seen["logs"]["invocation_logs"] or seen["traces"]["enabled"])
    assert "console." not in (HARNESS.parents[2] / "worker" / "mirror.js").read_text()


def test_its_configuration_copies_weekly_and_gives_the_hash_its_time():
    """What Cloudflare drops or defaults in silence: no schedule is no copy, 30 s of CPU may be no checked one,
    and under another name every node quietly loads from MetaBrainz's server."""
    import tomllib
    conf = tomllib.loads((HARNESS.parents[2] / "worker" / "mirror.toml").read_text())
    copy, = conf["workflows"]
    assert copy["schedules"] == ["17 3 * * SUN"] and copy["class_name"] == "MirrorCopy"
    assert conf["limits"]["cpu_ms"] == 300_000                  # the most there is; a step needs about 2 s, all of them 260
    assert [b["binding"] for b in conf["r2_buckets"]] == ["MIRROR"] and conf["workers_dev"] is True
    mb = pytest.importorskip("mb_dump_load")
    assert mb._MIRROR == f"https://{conf['name']}.sautium.workers.dev/musicbrainz"


def test_the_mirrors_brake_shares_no_count_with_another_worker():
    import tomllib
    ids = [r["namespace_id"] for f in (HARNESS.parents[2] / "worker").glob("*.toml")
           for r in tomllib.loads(f.read_text()).get("ratelimits", [])]
    assert len(ids) == len(set(ids)) and "1005" in ids


# ── the node's own client ────────────────────────────────────────────────────

@pytest.fixture
def served(tmp_path, monkeypatch):
    """The Worker on localhost, a dump of today's at MetaBrainz's, and a node that knows the key it is signed by."""
    mb = pytest.importorskip("mb_dump_load")
    import dump_common
    import metabrainz_key
    from tests import openpgp
    key, version = openpgp.new_key(), f"{datetime.now(timezone.utc) - timedelta(days=1):%Y%m%d-%H%M%S}"
    core, folder = os.urandom(4000), tmp_path / "fullexport" / version
    folder.mkdir(parents=True)
    sums = "".join(f"{hashlib.sha256(b).hexdigest()} *{n}\n" for n, b in
                   (("mbdump-derived.tar.bz2", core[:1500]), ("mbdump.tar.bz2", core))).encode()
    (folder.parent / "LATEST").write_text(version + "\n")
    for name, body in {"SHA256SUMS": sums, "mbdump.tar.bz2": core, "mbdump-derived.tar.bz2": core[:1500],
                       "SHA256SUMS.asc": openpgp.sign(key, sums, metabrainz_key.version_time(version) + timedelta(hours=5))}.items():
        (folder / name).write_bytes(body)
    worker = subprocess.Popen(["node", str(HARNESS), "--serve", str(folder.parent)], stdout=subprocess.PIPE, text=True)
    url = json.loads(worker.stdout.readline())["url"]

    def tell(what, **state):
        ask = urllib.request.Request(url.replace("/musicbrainz", f"/__harness/{what}"), json.dumps(state).encode(), method="POST")
        return json.load(urllib.request.urlopen(ask, timeout=60))
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(mb, "_MIRROR", url)
    monkeypatch.setattr(mb, "_METABRAINZ", "http://127.0.0.1:9/silent")
    monkeypatch.setattr(mb, "_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(mb, "VERSION_PATH", str(tmp_path / "data" / "VERSION"))
    monkeypatch.setattr(mb, "time", SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(mb, "refusing", lambda *a, **k: nullcontext())
    monkeypatch.setattr(dump_common, "RETRY_WAIT_S", 0.0)
    monkeypatch.setattr("desktop.config_manager.TAIL", 0)
    monkeypatch.setattr(metabrainz_key, "_KEY", key.public_key())
    yield SimpleNamespace(mb=mb, tell=tell, version=version, core=core)
    worker.kill()
    worker.wait()


def test_the_node_takes_from_the_worker_what_metabrainz_signed(served):
    assert served.mb.latest_version() is None                       # an empty mirror, and nobody behind it
    assert served.tell("copy")["error"] is None
    assert served.mb.latest_version() == served.version
    for archive, bytes_ in (("mbdump", served.core), ("mbdump-derived", served.core[:1500])):
        assert Path(served.mb.download(served.version, archive)).read_bytes() == bytes_


def test_the_nodes_download_goes_on_where_the_workers_line_broke(served):
    served.tell("copy")
    served.tell("state", drops=1000)

    class Back(served.mb.Hold):
        waits = 0

        def offline(self, seconds):
            self.waits += 1
            served.tell("state", fails=None, drops=None)
            return True
    hold = Back()
    assert Path(served.mb.download(served.version, hold=hold)).read_bytes() == served.core and hold.waits == 1
