"""The MusicBrainz dump from the project's mirror, MetaBrainz's own server
behind it (DB-MIRROR-1, backend/mb_dump_load.py): the mirror is trusted to be
there and never for what it gives. Two servers on localhost that honour Range,
the mirror's sums signed by a throwaway key pinned in MetaBrainz's place. What
the mirror's Worker answers is held to the same in tests/p2p/test_mirror_worker.py.
"""

import hashlib
import http.server
import os
import sys
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

mb = pytest.importorskip("mb_dump_load")
import dump_common  # noqa: E402
import metabrainz_key  # noqa: E402
from tests import openpgp  # noqa: E402

KEY = openpgp.new_key()
CORE, DERIVED = os.urandom(3 << 20), os.urandom(50_000)
CHUNK = 1 << 18


def _version(days_ago: float) -> str:
    return f"{datetime.now(timezone.utc) - timedelta(days=days_ago):%Y%m%d-%H%M%S}"


OFFERED, NEWEST = _version(5), _version(1)     # what the mirror offers, and MetaBrainz's own server


class _Source:
    """`files` by path; `fails`: a status for everything; `drops`: the bytes of
    an archive after which its line breaks, and it is gone."""

    def __init__(self):
        self.files, self.seen, self.fails, self.drops = {}, [], None, None
        source = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                rng = self.headers.get("Range")
                source.seen.append((self.path, rng))
                body = source.files.get(self.path)
                if source.fails or body is None:
                    return self.send_error(source.fails or 404)
                start = int(rng.removeprefix("bytes=").split("-")[0]) if rng else 0
                if start >= len(body):
                    return self.send_error(416)
                self.send_response(206 if rng else 200)
                self.send_header("Content-Length", str(len(body) - start))
                self.end_headers()
                if source.drops is not None and self.path.endswith("mbdump.tar.bz2"):
                    self.wfile.write(body[start:start + source.drops])
                    source.fails = 503
                    return self.connection.close()
                self.wfile.write(body[start:])

            def log_message(self, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def publish(self, version, core=CORE, key=KEY, signed=None, listed=None):
        sums = (f"{hashlib.sha256(DERIVED).hexdigest()} *mbdump-derived.tar.bz2\n"
                f"{hashlib.sha256(listed or core).hexdigest()} *mbdump.tar.bz2\n").encode()
        at = metabrainz_key.version_time(signed or version) + timedelta(hours=5)
        self.files.update({"/LATEST": version.encode() + b"\n",
                           f"/{version}/SHA256SUMS": sums,
                           f"/{version}/SHA256SUMS.asc": openpgp.sign(key, sums, at),
                           f"/{version}/mbdump.tar.bz2": core,
                           f"/{version}/mbdump-derived.tar.bz2": DERIVED})

    def archives(self):
        """What was asked of the core archive: from which byte."""
        return [int(rng.removeprefix("bytes=")[:-1]) if rng else 0
                for path, rng in self.seen if path.endswith("mbdump.tar.bz2")]


@pytest.fixture
def two(tmp_path, monkeypatch):
    mirror, metabrainz = _Source(), _Source()
    mirror.publish(OFFERED)
    metabrainz.publish(NEWEST, core=CORE[::-1])
    monkeypatch.setattr(mb, "_MIRROR", mirror.url)
    monkeypatch.setattr(mb, "_METABRAINZ", metabrainz.url)
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    monkeypatch.setattr(mb, "VERSION_PATH", str(tmp_path / "VERSION"))
    monkeypatch.setattr(metabrainz_key, "_KEY", KEY.public_key())
    monkeypatch.setattr(mb, "time", SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(dump_common, "RETRY_WAIT_S", 0.0)
    monkeypatch.setattr(dump_common, "_TAIL", 0)
    monkeypatch.setattr(mb, "refusing", lambda *a, **k: nullcontext())      # tests/test_mb_cut_load_db.py
    yield SimpleNamespace(mirror=mirror, metabrainz=metabrainz, data=tmp_path)
    for source in (mirror, metabrainz):
        source.server.shutdown()
        source.server.server_close()


def _held(two, version, **stats):
    (two.data / "VERSION").write_text(version)


# ── which version ────────────────────────────────────────────────────────────

def test_the_mirrors_version_is_taken_and_metabrainzs_server_is_not_asked(two):
    assert mb.latest_version() == OFFERED
    assert Path(mb.download(OFFERED)).read_bytes() == CORE
    assert two.metabrainz.seen == []


@pytest.mark.parametrize("days, whose", [(20.9, "the mirror's"), (21.1, "MetaBrainz's")])
def test_a_version_older_than_three_weeks_is_a_copy_nobody_keeps(two, days, whose):
    two.mirror.publish(_version(days))
    assert mb.latest_version() == (NEWEST if whose == "MetaBrainz's" else _version(days))


@pytest.mark.parametrize("said", [b"<html>", b"", b"99999999-999999", b"\xff\xfe", 404, 403, 429, 500, "silent"])
def test_whatever_is_wrong_with_the_mirror_metabrainzs_server_is_behind_it(two, said):
    if said == "silent":
        two.mirror.server.shutdown()
        two.mirror.server.server_close()
    elif isinstance(said, int):
        two.mirror.fails = said
    else:
        two.mirror.files["/LATEST"] = said
    assert mb.latest_version() == NEWEST


def test_nobody_answers_is_no_version(two):
    two.mirror.fails = two.metabrainz.fails = 503
    assert mb.latest_version() is None


def test_a_newer_dump_that_lacks_tables_asks_for_its_own_versions_archives(two, monkeypatch):
    """The mirror's older tables would make a catalogue of two versions of it."""
    lacks = []
    monkeypatch.setattr(mb, "missing_tables", lambda: lacks)
    _held(two, NEWEST)
    assert mb.latest_version() == OFFERED           # whoever asks compares
    lacks.append("mb_url")
    assert mb.latest_version() == NEWEST
    _held(two, OFFERED)
    assert mb.latest_version() == OFFERED


# ── the checksums ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("wrong", ["another key", "other bytes", "another version's", "no signature", "no checksums"])
def test_the_mirrors_checksums_count_under_metabrainzs_signature_alone(two, wrong):
    lie = CORE[:-1] + b"\0"
    two.mirror.publish(OFFERED, core=lie, key=openpgp.new_key() if wrong == "another key" else KEY,
                       signed=_version(400) if wrong == "another version's" else None)
    files, folder = two.mirror.files, f"/{OFFERED}"
    if wrong == "other bytes":
        files[f"{folder}/SHA256SUMS"] = files[f"{folder}/SHA256SUMS"].replace(b" *mbdump.", b"  mbdump.")
    if wrong.startswith("no "):
        del files[f"{folder}/SHA256SUMS" + (".asc" if wrong == "no signature" else "")]
    with pytest.raises(mb.NotOffered):                          # MetaBrainz's server has it no more
        mb.expected_sha256(OFFERED, "mbdump")
    two.metabrainz.publish(OFFERED)
    assert mb.expected_sha256(OFFERED, "mbdump") == hashlib.sha256(CORE).hexdigest()


# ── the bytes ────────────────────────────────────────────────────────────────

def test_wrong_bytes_are_thrown_away_and_fetched_from_metabrainzs_server_alone(two):
    two.mirror.publish(OFFERED, core=CORE[:-1] + b"\0", listed=CORE)
    two.metabrainz.publish(OFFERED)
    assert Path(mb.download(OFFERED)).read_bytes() == CORE
    assert two.mirror.archives() == [0] and two.metabrainz.archives() == [0]


def test_wrong_bytes_nobody_else_can_put_right_are_never_kept(two):
    two.mirror.publish(OFFERED, core=CORE[:-1] + b"\0", listed=CORE)
    with pytest.raises(mb.NotOffered, match=OFFERED):
        mb.download(OFFERED)
    assert not list(two.data.glob("*.tar.bz2"))


def test_a_download_the_mirror_leaves_in_the_middle_goes_on_from_the_same_byte(two):
    two.metabrainz.publish(OFFERED)
    two.mirror.drops = 4 * CHUNK
    assert Path(mb.download(OFFERED)).read_bytes() == CORE
    assert two.mirror.archives() == [0, 4 * CHUNK] and two.metabrainz.archives() == [4 * CHUNK]


def test_a_download_begun_at_metabrainzs_server_goes_on_from_the_mirror(two):
    (two.data / f"mbdump-{OFFERED}.tar.bz2").write_bytes(CORE[:5 * CHUNK])
    assert Path(mb.download(OFFERED)).read_bytes() == CORE
    assert two.mirror.archives() == [5 * CHUNK] and two.metabrainz.archives() == []


def test_a_part_spoiled_on_this_disk_is_no_fault_of_the_mirrors(two):
    two.metabrainz.publish(OFFERED)
    (two.data / f"mbdump-{OFFERED}.tar.bz2").write_bytes(bytes(5 * CHUNK))
    assert Path(mb.download(OFFERED)).read_bytes() == CORE
    assert two.mirror.archives() == [5 * CHUNK, 0] and two.metabrainz.archives() == []


class _Waits(dump_common.Hold):
    """A job's hold: it waits for the network for as long as it takes."""

    def __init__(self, then=lambda n: None):
        self.waits, self._then = 0, then

    def offline(self, seconds):
        self.waits += 1
        self._then(self.waits)
        return True


def test_with_the_whole_network_gone_the_mirror_is_the_first_asked_when_it_is_back(two):
    """A lid closed at 40 %: the rest is not left to the slow server for it."""
    two.metabrainz.publish(OFFERED)
    two.mirror.drops, two.metabrainz.fails = 4 * CHUNK, 503

    def back(n):
        if n == 20:                                             # hours: more than the tries a silence gets
            two.mirror.drops = two.mirror.fails = two.metabrainz.fails = None
    hold = _Waits(back)
    assert Path(mb.download(OFFERED, hold=hold)).read_bytes() == CORE
    assert hold.waits == 20 and two.mirror.archives()[-1] == 4 * CHUNK and len(two.metabrainz.archives()) == 19


def test_a_blip_of_the_mirrors_does_not_cost_a_version_nobody_else_has(two):
    """MetaBrainz's server keeps a week of versions: 404 is its usual word on the mirror's."""
    two.mirror.drops = 4 * CHUNK

    def back(n):
        if n == 5:
            two.mirror.drops = two.mirror.fails = None
    assert Path(mb.download(OFFERED, hold=_Waits(back))).read_bytes() == CORE
    assert two.mirror.archives()[-1] == 4 * CHUNK


def test_a_mirror_gone_for_good_gives_its_version_up(two):
    two.mirror.drops = 4 * CHUNK
    hold = _Waits()
    with pytest.raises(mb.NotOffered):
        mb.download(OFFERED, hold=hold)
    assert hold.waits == mb._TRIES                              # one after what it brought, then the tries but the last


def test_a_slow_line_of_metabrainzs_is_left_for_the_mirror(two, monkeypatch):
    """Whatever took the download to the slow server, the next connection asks the mirror first."""
    two.metabrainz.publish(OFFERED)
    two.mirror.fails = 503
    clock = SimpleNamespace(now=0.0)

    def monotonic():
        clock.now += 30.0                                       # a chunk in half a minute
        if two.metabrainz.archives():
            two.mirror.fails = None
        return clock.now
    monkeypatch.setattr(dump_common, "time", SimpleNamespace(monotonic=monotonic, sleep=lambda s: None, time=time.time))
    path = two.data / "core"
    dump_common.download_resumable(f"{two.mirror.url}/{OFFERED}/mbdump.tar.bz2", str(path), label="test",
                                   behind=[f"{two.metabrainz.url}/{OFFERED}/mbdump.tar.bz2"])
    assert path.read_bytes() == CORE
    assert two.metabrainz.archives() == [0] and two.mirror.archives()[1] > 0


@pytest.mark.parametrize("mirrors, metabrainzs, raised", [(404, 404, 404), (403, 404, 404), (404, 403, 403)])
def test_where_both_refuse_the_last_word_is_metabrainzs(two, mirrors, metabrainzs, raised):
    httpx = pytest.importorskip("httpx")
    two.mirror.fails, two.metabrainz.fails = mirrors, metabrainzs
    with pytest.raises(httpx.HTTPStatusError, match=str(raised)):
        dump_common.download_resumable(f"{two.mirror.url}/x", str(two.data / "x"), label="test",
                                       behind=[f"{two.metabrainz.url}/x"], hold=_Waits())
    assert len(two.mirror.seen) == len(two.metabrainz.seen) == 1


# ── the load ─────────────────────────────────────────────────────────────────

@pytest.fixture
def load(two, monkeypatch):
    """download_and_load down to the archives of a full load; `held`: the
    version in the database, `loads` what came to be loaded."""
    n = SimpleNamespace(held=None, loads=[], lacks=[], added=[], cut=None)

    def full(version, progress_cb, take_lock, hold, on_disk, force):
        sums = {a: mb.expected_sha256(version, a) for a in mb._archives()}
        paths = [mb.download(version, a, progress_cb, hold, sums[a]) for a in mb._archives()]
        n.loads.append((version, Path(paths[0]).read_bytes()))
        return True

    class Loaded(Exception):
        pass
    monkeypatch.setattr(mb, "_full_load", full)
    monkeypatch.setattr(mb, "loaded_version", lambda: n.held)
    monkeypatch.setattr(mb, "load_cut", lambda: n.cut)
    monkeypatch.setattr(mb, "cut_on_disk", lambda: None)
    monkeypatch.setattr(mb, "stats", lambda: {"loaded": n.held is not None, "missing_tables": n.lacks})
    monkeypatch.setattr(mb, "_load_archive", lambda archive, version, *a, tables, **k: n.added.append((version, tables)))

    @mb.contextmanager
    def lock(*a):
        yield lambda: None
        raise Loaded()                      # what follows a whole load is not this test's
    monkeypatch.setattr(mb, "load_lock", lock)

    def run(force=False, hold=None):
        try:
            return mb.download_and_load(force=force, hold=hold or _Waits())
        except Loaded:
            return "loaded"
    n.run = run
    return n


def test_a_first_load_and_an_update_take_the_mirrors(two, load):
    assert load.run() == "loaded"
    load.held = _version(50)
    assert load.run() == "loaded"
    assert load.loads == [(OFFERED, CORE)] * 2 and two.metabrainz.seen == []


@pytest.mark.parametrize("force", [False, True])
def test_a_newer_one_held_is_up_to_date_and_never_replaced_by_the_mirrors(two, load, force):
    load.held = NEWEST
    assert load.run(force) == {"version": NEWEST, "loaded": True, "up_to_date": True}
    load.held = OFFERED
    assert load.run(force) == ("loaded" if force else {"version": OFFERED, "loaded": True, "up_to_date": True})
    assert two.metabrainz.seen == []


def test_a_cut_load_takes_the_mirrors_whatever_it_was_of(two, load):
    """Its tables may hold two versions: whole and in minutes comes before newest."""
    load.held, load.cut = _version(50), {"version": NEWEST}
    assert load.run() == "loaded" and load.loads == [(OFFERED, CORE)]


def test_tables_added_since_come_from_the_archives_of_the_version_held(two, load, monkeypatch):
    monkeypatch.setattr("db_pool.db_execute", lambda *a, **k: {"n": 0})
    load.held, load.lacks = NEWEST, ["mb_tag"]
    assert load.run()["added"] == ["mb_tag"]
    assert load.added == [(NEWEST, [("mb_tag", "tag")])] and load.loads == []


@pytest.mark.parametrize("wrong", ["its signature", "its bytes", "gone in the middle", "its archives are gone"])
def test_a_version_the_mirror_cannot_give_gives_its_place_to_metabrainzs_newest(two, load, wrong):
    if wrong == "its signature":
        two.mirror.publish(OFFERED, key=openpgp.new_key())
    elif wrong == "its bytes":
        two.mirror.publish(OFFERED, core=CORE[:-1] + b"\0", listed=CORE)
    elif wrong == "gone in the middle":
        two.mirror.drops = 4 * CHUNK
    else:
        del two.mirror.files[f"/{OFFERED}/mbdump.tar.bz2"]
    assert load.run() == "loaded"
    assert load.loads == [(NEWEST, CORE[::-1])]
    assert [p.name for p in two.data.glob("mbdump-2*")] == [f"mbdump-{NEWEST}.tar.bz2"]


def test_a_version_the_mirror_replaced_meanwhile_gives_its_place_to_the_mirrors_next(two, load, monkeypatch):
    """A download that waited two days for the music: the one before is kept for one."""
    before = _version(48)
    real, asked = mb.latest_version, []
    monkeypatch.setattr(mb, "latest_version", lambda *but: asked.append(but) or (real(*but) if but else before))
    assert load.run() == "loaded"
    assert asked == [(), (before,)] and load.loads == [(OFFERED, CORE)]


def test_two_versions_nobody_has_end_the_load_with_the_reason(two, load):
    two.mirror.fails = 404
    del two.metabrainz.files[f"/{NEWEST}/SHA256SUMS"]           # its folder is there before its files are
    with pytest.raises(mb.NotOffered, match=f"MusicBrainz's {NEWEST} is not offered any more"):
        load.run()


# ── the night's check ────────────────────────────────────────────────────────

@pytest.mark.parametrize("held, outcome", [(None, "newer"), (_version(50), "newer"), (OFFERED, "current"),
                                           (NEWEST, "current")])
def test_the_nights_check_queues_only_what_is_newer(two, load, monkeypatch, held, outcome):
    import dump_job
    store, started = {}, []
    job = dump_job.DumpJob("musicbrainz", "mb_dump_load", "musicbrainz", read=store.get, write=store.__setitem__,
                           notify=lambda: None)
    monkeypatch.setattr(job, "start", lambda force, until: started.append(until))
    load.held = held
    assert job.nightly_check(until=time.time() + 3600) == (outcome == "newer") == bool(started)
    assert store["musicbrainz.last_check"]["outcome"] == outcome and two.metabrainz.seen == []
