"""A person's Cancel of an offline database's download or load (B-667): the
row had a progress line and a bar, and nothing to stop 25 GB with.

The job over a loader that stands in, as tests/test_dump_night.py has it, and
over a mirror on this machine; the real loaders are cancelled in
tests/test_dump_cancel_db.py."""

import http.server
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import dump_common  # noqa: E402
import dump_job  # noqa: E402
from desktop.p2p import load_meter  # noqa: E402
from tests.test_dump_night import WAIT, _fetching, _job, _Loader, _next_start, _until, _waits, mirror  # noqa: E402,F401

BODY = os.urandom(3 << 20)
STOPPED = "test.dump_stopped"


@pytest.fixture(autouse=True)
def nothing_plays():
    yield
    load_meter.listening.set(False)
    assert _until(lambda: not dump_job._line)


@pytest.fixture
def stalling():
    """A mirror whose line gives `gives` bytes of an answer and then nothing, until it is let go."""
    m = SimpleNamespace(seen=[], gives=1 << 20, go=threading.Event())

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            m.seen.append(rng)
            start = int(rng.removeprefix("bytes=").split("-")[0]) if rng else 0
            self.send_response(206 if rng else 200)
            self.send_header("Content-Length", str(len(BODY) - start))
            self.end_headers()
            self.wfile.write(BODY[start:start + m.gives])
            self.wfile.flush()
            m.go.wait(60)

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    m.url = f"http://127.0.0.1:{server.server_port}/dump"
    yield m
    m.go.set()
    server.shutdown()
    server.server_close()


def _ended(job, seconds=WAIT):
    return _until(lambda: not job.state["running"] and job not in dump_job._line, seconds)


def _is_stopped(job, store):
    """Ended by the Cancel and by nothing else, and every page reads so."""
    row = job.section()
    return (job.state["error"] is None and not job.state["cancelling"] and job.state["progress"] == ""
            and store[STOPPED] is True and row["stopped"] and row["update"]["stops"] is None)


def _nobody_takes_it_up(job, store, loader):
    """Neither the night's check, which does not ask the mirror, nor the next start."""
    def asked():
        raise AssertionError("the mirror was asked")
    was, loader.latest_version = loader.latest_version, asked
    try:
        checked = store.get("test.last_check")
        assert not job.nightly_check(until=time.time() + 3600) and store.get("test.last_check") == checked
        assert not _next_start(job, dict(store)).state["running"]
    finally:
        loader.latest_version = was
    return True


@pytest.mark.parametrize("mends", [False, True], ids=["nothing to mend", "a cut load's tables to mend"])
def test_one_cancelled_behind_the_other_databases_job_leaves_the_line_and_never_runs(monkeypatch, mends):
    first, _ = _job(monkeypatch, (other := _Loader("_cancel_other", latest="v2", loaded="v1")))
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_queued", latest="v2", loaded="v1")))
    going, over, mended = threading.Event(), threading.Event(), []
    other.download_and_load = lambda *a, **k: going.set() or over.wait(WAIT) and {}
    loader.cut_short = loader.to_mend = lambda: mends and not mended
    loader.mend = lambda progress: mended.append(1)
    loader.cut_on_disk = lambda: {"version": "v2"} if mends else None
    first.start()
    assert going.wait(WAIT)
    job.start()
    assert job.section()["update"]["stops"] == "download"
    assert job.cancel()
    if mends:                                           # its tables wait for the worker, and nothing more
        assert job.state["running"] and job.section()["update"]["stops"] is None and not job.cancel()
    else:
        assert _is_stopped(job, store) and dump_job._line == [first] and not job.cancel()
        job.start()                                     # asked for again before the line came to the first
        assert job.cancel() and dump_job._line == [first]
    over.set()
    assert _ended(first) and _ended(job)
    assert not loader.loads and mended == [1] * mends and _is_stopped(job, store)
    assert _nobody_takes_it_up(job, store, loader)

    job.start()
    assert _ended(job) and len(loader.loads) == 1 and not store[STOPPED] and not job.section()["stopped"]


def test_a_cancel_reaches_a_job_that_waits_for_the_music(monkeypatch):
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_music", latest="v2", loaded="v1")))
    load_meter.listening.set(True)
    job.start()
    assert _until(lambda: job.state["waiting"]) and store["test.dump_wished"]
    assert job.cancel() and _ended(job) and not loader.loads
    assert _is_stopped(job, store) and not job.state["waiting"] and not store["test.dump_wished"]
    assert _nobody_takes_it_up(job, store, loader)


def test_a_cancel_reaches_a_download_that_waits_for_its_mirror(tmp_path, monkeypatch, mirror):  # noqa: F811
    monkeypatch.setattr(dump_common, "RETRY_WAIT_S", 60.0)
    monkeypatch.setattr(dump_job, "_word", threading.Event())           # none left by another test
    loader, job, store = _fetching(monkeypatch, "_cancel_503", mirror.url, tmp_path / "dump.tar")
    mirror.fails = 503
    job.start()
    assert _until(lambda: _waits(job))
    assert job.section()["update"]["stops"] == "download"
    asked = len(mirror.seen)
    assert job.cancel() and _ended(job) and _is_stopped(job, store) and len(mirror.seen) == asked
    mirror.fails = None
    job.start()
    assert _ended(job) and job.state["error"] is None and (tmp_path / "dump.tar").exists()


def test_a_download_cancelled_on_a_line_that_stalls_ends_now_and_the_next_goes_on_from_it(tmp_path, monkeypatch,
                                                                                         stalling):
    """The line gives nothing for up to two minutes before the client leaves it: pressed because of just that."""
    path = tmp_path / "dump.tar"
    loader, job, store = _fetching(monkeypatch, "_cancel_stalled", stalling.url, path)
    job.start()
    assert _until(lambda: path.exists() and path.stat().st_size == 1 << 20), job.state
    pressed = time.monotonic()
    assert job.cancel() and job.state["cancelling"] and job.cancel()        # pressed twice it is one
    with pytest.raises(dump_job.StillCancelling):
        job.start()
    assert _ended(job) and time.monotonic() - pressed < 3
    assert _is_stopped(job, store) and path.read_bytes() == BODY[:1 << 20]
    assert _nobody_takes_it_up(job, store, loader)

    stalling.gives = len(BODY)
    stalling.go.set()
    job.start()
    assert _ended(job) and job.state["error"] is None and path.read_bytes() == BODY
    assert stalling.seen == [None, f"bytes={1 << 20}-"] and not store[STOPPED]


def test_a_checksum_is_left_at_its_next_block(tmp_path, monkeypatch):
    path, read = tmp_path / "dump.tar", []
    path.write_bytes(bytes(40 << 20))
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_verify", latest="v2", loaded="v1")))
    real = dump_common.sha256_file

    def blocks(p, on_bytes, hold):
        def hashed(done):
            read.append(done)
            assert job.cancel()
        return real(p, hashed, hold)
    monkeypatch.setattr(dump_common, "sha256_file", blocks)
    loader.download_and_load = lambda progress, force, hold: dump_common.verified(str(path), "ab" * 32, progress, hold)
    job.start()
    assert _ended(job) and read == [1 << 22] and _is_stopped(job, store) and path.exists()


@pytest.mark.parametrize("pressed", ["before its last step", "after it", "as it has nothing to do", "as it ends"])
def test_a_cancel_pressed_as_a_load_ends_stops_it_or_leaves_it_whole_and_never_the_next(monkeypatch, pressed):
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_late", latest="v2", loaded="v1")))
    said, whole = [], []

    def load(progress, force, hold):
        progress({"phase": "loading"})
        if pressed in ("before its last step", "as it has nothing to do"):
            said.append(job.cancel())
        if pressed == "as it has nothing to do":
            return {"up_to_date": True}
        hold.finishing()                                    # raises, or no Cancel is taken from here on
        if pressed == "after it":
            assert job.section()["update"]["stops"] is None
            said.append(job.cancel())
        hold()
        whole.append(1)
        return {}
    loader.download_and_load = load
    if pressed == "as it ends":
        job._post_load = lambda j, result: said.append(job.cancel())
    job.start()
    assert _ended(job) and job.state["error"] is None and not job.state["cancelling"]
    if pressed == "before its last step":
        assert said == [True] and not whole and _is_stopped(job, store)
    else:
        assert said == [pressed == "as it has nothing to do"] and not store.get(STOPPED)
        assert store["test.last_update_at"] and not job.cancel() and not store.get(STOPPED)
    loader.download_and_load = lambda *a, **k: whole.append(2) or {}
    job.start()
    assert _ended(job) and whole[-1] == 2 and job.state["error"] is None and not store.get(STOPPED)


def test_the_word_is_kept_before_anything_ends(monkeypatch):
    """The node goes off between the press and the end: its next start takes nothing up."""
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_word", latest="v2", loaded=None)))
    begun, over = threading.Event(), threading.Event()

    def load(progress, force, hold):
        progress({"phase": "loading"})
        begun.set()
        assert over.wait(WAIT)
        hold()
    loader.download_and_load = load
    loader.cut_on_disk = lambda: {"version": "v2"}          # its archives are whole on the disk
    job.start()
    assert begun.wait(WAIT) and job.section()["update"]["stops"] == "loading"
    assert job.cancel()
    cut = dict(store)
    assert cut[STOPPED] and not _next_start(job, cut).state["running"]
    over.set()
    assert _ended(job) and _is_stopped(job, store)


@pytest.mark.parametrize("ran", ["a download", "a start's job"])
def test_a_night_that_asked_its_mirror_as_a_person_cancelled_queues_nothing(monkeypatch, ran):
    """It looked for their word before it asked, and the mirror took its time."""
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_night", latest="v2", loaded="v1")))
    asked, answers, begun, over, queued = (threading.Event() for _ in range(5))

    def latest():
        asked.set()
        assert answers.wait(WAIT)
        return "v2"
    loader.latest_version = latest
    if ran == "a download":
        def load(progress, force, hold):
            loader.loads.append(1)
            begun.set()
            while not over.is_set():
                hold()
                over.wait(0.01)
        loader.download_and_load = load
        job.start()
    else:                                               # one that waits in the line, for the night to take it over
        other, _ = _job(monkeypatch, (first := _Loader("_cancel_night_first", latest="v2", loaded="v1")))
        first.download_and_load = lambda *a, **k: begun.set() or over.wait(WAIT) and {}
        other.start()
        left = [1]
        loader.cut_short = loader.to_mend = lambda: bool(left)
        loader.cut_on_disk = lambda: {"version": "v2"}
        loader.mend = lambda progress: left.clear()
        job.finish_cut()
    assert begun.wait(WAIT)
    night = threading.Thread(target=lambda: queued.set() if job.nightly_check(time.time() + 3600) else None)
    night.start()
    assert asked.wait(WAIT) and job.cancel()
    if ran == "a download":
        assert _ended(job)
    answers.set()
    night.join(WAIT)
    over.set()
    assert _ended(job) and not queued.is_set() and _is_stopped(job, store)
    assert len(loader.loads) == (1 if ran == "a download" else 0) and store["test.last_check"]["outcome"] == "busy"


def test_a_word_that_cannot_be_kept_cancels_nothing(monkeypatch):
    job, _store = _job(monkeypatch, (loader := _Loader("_cancel_unkept", latest="v2", loaded="v1")))
    load_meter.listening.set(True)
    job.start()
    assert _until(lambda: job.state["waiting"])
    write, job._write = job._write, lambda key, value: 1 / 0
    with pytest.raises(ZeroDivisionError):
        job.cancel()
    job._write = write
    assert job.state["running"] and not job.state["cancelling"]
    load_meter.listening.set(False)
    assert _ended(job) and loader.loads


@pytest.mark.parametrize("starts", ["finishes the cut load", "only mends it"])
def test_what_a_start_does_is_cancelled_where_it_loads(monkeypatch, starts):
    """Putting right what a cut load left is nothing a person asks to stop: the tables are read whole without it."""
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_start", latest="v2", loaded="v1")))
    begun, over, left = threading.Event(), threading.Event(), [1]
    loader.cut_short = loader.to_mend = lambda: bool(left)
    loader.cut_on_disk = lambda: {"version": "v2"} if starts == "finishes the cut load" else None

    def mend(progress):
        begun.set()
        assert over.wait(WAIT)
        left.clear()
    loader.mend = mend
    job.finish_cut()
    assert begun.wait(WAIT)
    finishes = starts == "finishes the cut load"
    assert job.section()["update"]["stops"] == ("loading" if finishes else None) and job.cancel() is finishes
    over.set()
    assert _ended(job) and not loader.loads and not left and job.state["error"] is None
    assert bool(store.get(STOPPED)) is finishes and not job.state["finishes_cut"]


def test_an_archive_that_waited_for_this_sautium_is_not_said_to_be_cut(monkeypatch):
    """Its load is one to stop from the start's first word on, as the end of a cut one is."""
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_waited", latest="v2", loaded="v1")))
    loader.cut_on_disk = lambda: {"version": "v2"}
    load_meter.listening.set(True)
    job.finish_cut()
    assert _until(lambda: job.state["waiting"])
    row = job.section()["update"]
    assert not row["finishes_cut"] and row["stops"] == "loading"
    assert job.cancel() and _ended(job) and _is_stopped(job, store) and not loader.loads


def test_a_cut_load_whose_archives_are_gone_is_a_download_to_stop(monkeypatch):
    job, _store = _job(monkeypatch, (loader := _Loader("_cancel_anew", latest="v2", loaded="v1")))
    left, seen = [1], []
    loader.cut_short = loader.to_mend = lambda: bool(left)
    loader.mend = lambda progress: left.clear()

    def load(progress, force, hold):
        for phase in ("checking", "downloading", "verifying", "loading"):
            progress({"phase": phase})
            seen.append(job.section()["update"]["stops"])
    loader.download_and_load = load
    job.start()
    assert _ended(job) and job.state["error"] is None and seen == ["download"] * 3 + ["loading"]


def test_a_start_after_a_node_that_went_amid_a_cancel_takes_nothing_up(monkeypatch):
    """Their word is written first, and the older wish for the same download was still there."""
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_amid", latest="v2", loaded="v1")))
    store.update({STOPPED: True, "test.dump_wished": True})
    job.finish_cut()
    assert _ended(job) and not loader.loads and store[STOPPED] and job.section()["stopped"]
    job.start()
    assert _ended(job) and len(loader.loads) == 1 and not store[STOPPED] and not store["test.dump_wished"]


@pytest.mark.parametrize("comes", ["in the block", "heard in the block", "behind its commit", "behind the block"])
def test_a_cancel_ends_the_block_it_comes_in_and_nothing_after_it(monkeypatch, comes):
    """The block's session goes back to the pool, and serves somebody else by the next press: or by the end of this one,
    where the load hears the word itself, at a hold amid the block, before who pressed comes to end it."""
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_block", latest="v2", loaded="v1")))
    ended, done, go, who = [], [], threading.Event(), threading.Thread(target=job.cancel)

    def load(progress, force, hold):
        with hold.ended_by(lambda: ended.append("the block's session")):
            if comes == "heard in the block":
                monkeypatch.setattr(load_meter.listening, "interrupt", lambda: go.wait(WAIT))
                who.start()
                assert _until(lambda: job.in_hand.cancelled)
                hold()
            if comes == "behind its commit":
                hold.before_commit()
            if comes != "behind the block":
                assert job.cancel()
            done.append("the block")            # it saw nothing of its end
        done.append("what stands behind it")    # the indexes of a table in use, and the load goes on
        if comes == "behind the block":
            assert job.cancel()
        hold()
        done.append("the next table")
    loader.download_and_load = load
    job.start()
    assert _ended(job) and _is_stopped(job, store)
    if comes == "heard in the block":
        go.set()
        who.join(WAIT)
        assert not ended and not done
        return
    in_it = comes == "in the block"
    assert ended == ["the block's session"] * in_it
    assert done == ["the block"] + ["what stands behind it"] * (not in_it)


def test_what_a_cancelled_load_left_is_put_right_at_once_or_said(monkeypatch):
    """The next start may be weeks away."""
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_mends", latest="v2", loaded="v1")))
    left, mended = [], []

    def load(progress, force, hold):
        left.append("a table without its indexes")
        progress({"phase": "indexing"})
        job.cancel()
        hold()
    loader.download_and_load = load
    loader.cut_short = lambda: bool(left)
    loader.mend = lambda progress: mended.append(job.state["cancelling"]) or left.clear()
    job.start()
    assert _ended(job) and mended == [True] and not left and _is_stopped(job, store)
    loader.mend = lambda progress: 1 / 0
    job.start()
    assert _ended(job) and job.state["error"] == "division by zero" and store[STOPPED]


def test_the_page_asks_for_a_cancel_and_for_the_kept_part_alone(monkeypatch):
    from fastapi import HTTPException
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    job, store = _job(monkeypatch, (loader := _Loader("_cancel_routes", latest="v2", loaded="v1")))
    kept = [26 * 10 ** 8]
    loader.stats = lambda: {"loaded": True, "kept_bytes": sum(kept)}
    loader.delete_kept = lambda: kept.pop()
    loader.delete_dump = lambda: pytest.fail("the database was deleted")
    with pytest.raises(HTTPException) as nothing:
        settings_router._dump_cancel(job)
    assert nothing.value.status_code == 409 and STOPPED not in store

    load_meter.listening.set(True)
    job.start()
    assert _until(lambda: job.state["waiting"]) and job.section()["kept_bytes"] == 0
    with pytest.raises(HTTPException) as runs:
        settings_router._dump_delete_kept(job)
    assert runs.value.status_code == 409 and kept
    job.state["cancelling"] = True
    with pytest.raises(HTTPException) as early:
        settings_router._dump_update(job, False)
    assert early.value.status_code == 409 and "still being cancelled" in early.value.detail
    job.state["cancelling"] = False
    assert settings_router._dump_cancel(job) == {"success": True} and _ended(job)
    row = job.section()
    assert row["loaded"] and row["stopped"] and row["kept_bytes"] == 26 * 10 ** 8 and not row["cut"]
    assert settings_router._dump_delete_kept(job) == {"success": True, "freed_bytes": 26 * 10 ** 8}
    row = job.section()
    assert row["loaded"] and row["stopped"] and row["kept_bytes"] == 0
