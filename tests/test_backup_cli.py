"""The backup CLI's contract with its callers (backend/backup.py,
desktop/backup_task.py, desktop/config_manager.load_env_file): the JSON
event lines the launcher reads, the terminal counter the weekly task's log
filter strips, the stdin cancel, the env file's reader (its bootstrap:
test_launcher_cli_env_db). The job itself runs against the live database as
`python -m backup selftest`."""

import io
import json
import logging
import sys
import threading
from pathlib import Path

import pytest

from desktop import backup_task
from desktop.config_manager import load_env_file

REPO_BACKEND = None


@pytest.fixture(scope="module")
def backup_mod():
    """backend/backup.py imports `config` (backend flat import) at load."""
    from pathlib import Path
    backend = Path(__file__).resolve().parent.parent / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    return pytest.importorskip("backup")


def test_json_progress_lines_are_one_object_each(backup_mod, capsys):
    p = backup_mod.JsonProgress()
    p("counting")
    p("dumping", bytes=1024)
    p("paused", reason="playback")
    p.done({"path": backup_mod.Path("/x/a.sbk"), "size": 10, "sha256": "ab", "dump_size": 9})
    p.failed("boom")
    p.cancelled()
    lines = capsys.readouterr().out.strip().splitlines()
    events = [json.loads(line) for line in lines]
    assert events == [
        {"phase": "counting"},
        {"phase": "dumping", "bytes": 1024},
        {"phase": "paused", "reason": "playback"},
        {"phase": "done", "path": "/x/a.sbk", "name": "a.sbk", "size": 10, "sha256": "ab", "dump_size": 9},
        {"phase": "error", "message": "boom"},
        {"phase": "cancelled"},
    ]


def test_human_progress_keeps_the_words_the_weekly_filter_strips(backup_mod, capsys):
    p = backup_mod.HumanProgress()
    p("counting")
    p("dumping", bytes=5_000_000)
    p("identity")
    out = capsys.readouterr().out.replace("\r", "\n")
    kept = [ln.strip() for ln in out.splitlines() if ln.strip()]
    assert kept == ["counting…", "dumping… 5 MB", "identity…"]


def test_a_restore_says_each_step_on_a_line_no_log_line_shares(backup_mod, capsys, monkeypatch):
    """B-207 (MASTER-PI §23.5): the restore's counter stood at `3,557 MB /
    3,560 MB` for the whole index phase with a log line glued to it, and the
    restore looked hung. Its first lines say what it may take and not to
    stop it; the data's counter ends at its total on a line of its own; each
    step after it is said as it begins, with the time since the start; a
    log line ends a redrawn line before it."""
    monkeypatch.setenv("COLUMNS", "120")
    p = backup_mod.HumanProgress()
    log = logging.getLogger("console-words-test")
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(backup_mod.TERMINAL.before_log)
    log.addHandler(handler)
    log.propagate = False
    try:
        p("preparing", up_to_minutes=20)
        p("restoring", bytes=0, total=3_560_000_000, elapsed=0.4)
        log.warning("the restore's index builds run at maintenance_work_mem 2097152kB")
        p("restoring", bytes=1_200_000_000, total=3_560_000_000, elapsed=61.0)
        p("restoring", bytes=3_557_000_000, total=3_560_000_000, elapsed=170.2, done=True)
        p("building", kind="CONSTRAINT", name="albums_pkey", n=1, of=2, elapsed=171.0)
        p("building", kind="CONSTRAINT", name="tracks_pkey", n=2, of=2, elapsed=183.5)
        p("building", kind="INDEX", name="idx_embedding_segments_vector", n=47, of=223, elapsed=272.9)
        p("migrating", elapsed=716.0)
        p("swapping", elapsed=717.0)
    finally:
        log.removeHandler(handler)
    out = capsys.readouterr().out
    assert out.endswith("\n")
    # what stays on the screen of each line: the last redraw of it
    seen = [line.rsplit("\r", 1)[-1].rstrip() for line in out.split("\n")[:-1]]
    assert seen == [
        "This restore may take up to about 20 minutes on this machine. Do not stop it: a restore stopped "
        "half-way keeps nothing, and the next one starts from the beginning.",
        "Some of its steps stand on one line for minutes; the line moves when the next step begins.",
        "loading the data… 0 MB / 3,560 MB · 0 s",
        "the restore's index builds run at maintenance_work_mem 2097152kB",
        "loading the data… 3,560 MB / 3,560 MB · 2 min 50 s",
        "building keys… 2 of 2 · 3 min 03 s · tracks_pkey",
        "building indexes… 47 of 223 · 4 min 32 s · idx_embedding_segments_vector",
        "bringing the database to this version and this machine… · 11 min 56 s",
        "putting the restored database in place… · 11 min 57 s",
    ]
    # a redrawn line never wraps: \r redraws only a wrapped line's last part
    monkeypatch.setenv("COLUMNS", "40")
    p("building", kind="INDEX", name="idx_a_name_far_longer_than_the_window_is_wide", n=48, of=223, elapsed=273.0)
    assert max(len(part) for part in capsys.readouterr().out.split("\r")) <= 39
    backup_mod.TERMINAL.end()


def test_stdin_cancel_on_the_word_and_on_eof(backup_mod):
    token = backup_mod.nb.CancelToken()
    t = backup_mod.watch_stdin_for_cancel(token, stream=io.StringIO("noise\nCancel\nmore\n"))
    t.join(2)
    assert token.event.is_set()
    token2 = backup_mod.nb.CancelToken()
    t2 = backup_mod.watch_stdin_for_cancel(token2, stream=io.StringIO(""))
    t2.join(2)
    assert token2.event.is_set()                 # the parent went away


def test_a_cancel_ends_what_a_job_waits_in_and_nothing_after_it(backup_mod):
    token, ended = backup_mod.nb.CancelToken(), []

    def of(step):
        return lambda: ended.append(step)
    done, now = of("done"), of("now")
    token.add(done)
    token.remove(done)
    token.add(now)
    token.request()
    assert token.event.is_set() and ended == ["now"]
    token.add(of("begun after the Cancel"))
    assert ended == ["now", "begun after the Cancel"]


def test_load_env_file_skips_comments_and_blanks(tmp_path):
    env = tmp_path / "backend.env"
    env.write_text("# generated\n\nPOSTGRES_DB=sautium\nPG_BIN=C:\\x\\pgsql\\bin\n"
                   "EMPTY=\nBROKEN LINE\n", encoding="utf-8")
    assert load_env_file(env) == {"POSTGRES_DB": "sautium", "PG_BIN": "C:\\x\\pgsql\\bin", "EMPTY": ""}
    assert load_env_file(tmp_path / "missing.env") == {}


def test_describe_event_and_latest_backup(tmp_path):
    assert backup_task.describe_event({"phase": "dumping", "bytes": 2 * 1024 ** 3}).startswith("Backup: 2.0 GB")
    assert backup_task.describe_event({"phase": "done", "name": "a.sbk", "size": 5 * 1024 ** 2}) == "Backup done: a.sbk (5 MB)"
    assert backup_task.describe_event({"phase": "error", "message": "x"}) == "Backup failed: x"
    assert backup_task.describe_event({"phase": "plan", "scopes": {"analysed": 5000, "engaged": 4237, "owned": 3757}},
                                      "Export") == ("Export: 5,000 albums with analysis here, 4,237 owned or "
                                                    "listened to, 3,757 owned")
    assert backup_task.latest_backup(tmp_path) is None
    from desktop import node_backup as nb
    for name in ("old.sbk", "new.sbk"):
        with open(tmp_path / name, "wb") as fp:
            w = nb.BackupWriter(fp, seed=bytes(32), username="vale", chunk_size=64,
                                created_at="2026-09-14T00:00:00Z")
            w.add_member(nb.MANIFEST_MEMBER, b"{}")
            w.finish()
    import os, time
    os.utime(tmp_path / "old.sbk", (time.time() - 100, time.time() - 100))
    last = backup_task.latest_backup(tmp_path)
    assert last["name"] == "new.sbk" and last["username"] == "vale" and last["created_at"] == "2026-09-14T00:00:00Z"


def test_what_an_import_leaves_out_is_said_by_kind_and_one_as_one():
    assert backup_task.left_out_words({"albums": 55, "tracks": 2}) == (
        "Not imported, as their ids do not match their names: 55 albums, 2 tracks.")
    assert backup_task.left_out_words({"albums": 1, "tracks": 1, "artists": 1, "genres": 1_200}) == (
        "Not imported, as their ids do not match their names: 1 album, 1 track, 1 artist, 1,200 genres.")


def test_head_commit_reads_git_files_without_spawning(tmp_path):
    from desktop import updater
    sha = "0123456789abcdef0123456789abcdef01234567"
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    assert updater.head_commit(tmp_path) is None            # ref not written yet
    (git / "refs" / "heads" / "main").write_text(sha + "\n")
    assert updater.head_commit(tmp_path) == sha[:12]
    (git / "refs" / "heads" / "main").unlink()
    (git / "packed-refs").write_text("# pack-refs with: peeled fully-peeled sorted \n"
                                     f"{sha} refs/heads/main\n^deadbeef\n")
    assert updater.head_commit(tmp_path) == sha[:12]
    (git / "HEAD").write_text(sha.replace("0", "f") + "\n")   # detached
    assert updater.head_commit(tmp_path) == sha.replace("0", "f")[:12]
    (git / "HEAD").write_text("garbage")
    assert updater.head_commit(tmp_path) is None
    assert updater.head_commit(tmp_path / "nowhere") is None
    # a linked worktree: .git is a file pointing at the real gitdir
    wt = tmp_path / "wt"; wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {git}\n")
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    assert updater.head_commit(wt) == sha[:12]


def test_the_cli_takes_no_password(backup_mod):
    """The file is keyed on the node's own seed (SEC-S5): no subcommand
    reads a password, from a variable, a pipe or a prompt."""
    for argv in (["create", "--password-env", "P2P_PASSWORD"], ["create", "--password-stdin"],
                 ["inspect", "x.sbk", "--no-password"], ["restore", "x.sbk", "--identity"],
                 ["merge", "x.sbk", "--password-env", "P2P_PASSWORD"]):
        with pytest.raises(SystemExit) as refused:
            backup_mod.parser().parse_args(argv)
        assert refused.value.code == 2, argv                     # argparse: no such option
    assert backup_mod.parser().parse_args(["inspect", "x.sbk", "--manifest"]).manifest
    source = Path(backup_mod.__file__).read_text(encoding="utf-8")
    assert "getpass" not in source and "verify_password" not in source
    assert "--password" not in Path(backup_task.__file__).read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "linux", reason="prctl is Linux's")
def test_the_backup_cli_holds_no_secret_where_its_user_reads_it(backup_mod):
    """It holds the node's seed: it is undumpable, and drops the node's
    credentials from its environment before pg_dump or pg_restore start."""
    import ctypes
    import os
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        os.environ["POSTGRES_PASSWORD"] = "a made-up database password"
        try:
            backup_mod.main(["--help"])
        except SystemExit:
            pass
        left = "POSTGRES_PASSWORD" in os.environ
        os.write(w, f"{ctypes.CDLL(None).prctl(3, 0, 0, 0, 0)} {left}".encode())
        os._exit(0)
    os.close(w)
    out = os.read(r, 32).decode()
    os.waitpid(pid, 0)
    assert out == "0 False"


class _Hold:
    def __init__(self, _dsn):
        pass

    def sole_maker(self, person=False):
        return False

    def say_making(self):
        pass

    def wait(self, on_pause=None):
        pass

    def cancel(self):
        pass

    def close(self):
        pass


def _key():
    from desktop.node_identity import key_from_seed
    return key_from_seed(bytes(range(32)))


def test_create_keys_the_backup_on_the_nodes_own_seed_an_anonymous_ones_too(backup_mod, tmp_path,
                                                                              monkeypatch):
    import p2p_identity
    from desktop import node_identity as ni
    ni.write_account(tmp_path, ni.new_account("anon-1a2b", "", source="form", anonymous=True))
    key = _key()
    monkeypatch.setattr(p2p_identity, "load_signing_key", lambda _settings: key)
    monkeypatch.setattr(backup_mod, "node", lambda: {"username": "anon-1a2b",
                                                     "pubkey": ni.public_hex(key)})
    monkeypatch.setattr(backup_mod, "identity_dir", lambda: tmp_path)
    monkeypatch.setattr(backup_mod, "PlaybackHold", _Hold)
    monkeypatch.setattr(backup_mod, "pg_target", lambda: None)
    monkeypatch.setattr(backup_mod, "build_identity", lambda: {"commit": "c" * 40, "build": "test"})
    made = []
    monkeypatch.setattr(backup_mod.nb, "create_backup", lambda out, **kw: made.append(kw) or {})
    backup_mod.create(out_dir=tmp_path / "out")
    assert made[0]["seed"] == bytes(range(32)) and made[0]["username"] == "anon-1a2b"


def test_a_node_with_no_key_yet_makes_no_backup_and_says_why(backup_mod, tmp_path, monkeypatch):
    import p2p_identity
    from desktop import node_identity as ni
    monkeypatch.setattr(p2p_identity, "load_signing_key", lambda _settings: None)
    monkeypatch.setattr(backup_mod, "identity_dir", lambda: tmp_path)
    monkeypatch.setattr(backup_mod, "PlaybackHold", _Hold)
    with pytest.raises(backup_mod.nb.Refused, match="no identity yet"):
        backup_mod.create(out_dir=tmp_path / "out")
    ni.write_account(tmp_path, ni.new_account("owner", "a made-up passphrase amber", source="form"))
    with pytest.raises(backup_mod.nb.Refused,
                       match="key is still being made — back up once it is ready"):
        backup_mod.create(out_dir=tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_one_backup_of_a_node_is_made_at_a_time_whoever_makes_it(backup_mod, scratch_dsn, tmp_path, monkeypatch):
    """The Web UI's job, the weekly task and a hand-run CLI are separate
    processes: the second is refused while the first holds the making's lock,
    and the first's part file — which a starting maker clears as a dead job's
    — is left alone."""
    import p2p_identity
    key = _key()
    monkeypatch.setattr(p2p_identity, "load_signing_key", lambda _settings: key)
    monkeypatch.setattr(backup_mod, "node", lambda: {"username": "owner", "pubkey": "ab" * 32})
    monkeypatch.setattr(type(backup_mod.settings), "database_url", property(lambda self: scratch_dsn))
    monkeypatch.setattr(backup_mod, "build_identity", lambda: {"commit": "c" * 40, "build": "test"})
    monkeypatch.setattr(backup_mod, "pg_target", lambda: None)
    monkeypatch.setattr(backup_mod, "identity_dir", lambda: tmp_path)
    made = []
    monkeypatch.setattr(backup_mod.nb, "create_backup", lambda out, **kw: made.append(out) or {"name": "x.sbk"})
    part = tmp_path / ("running" + backup_mod.nb.PART_SUFFIX)
    part.write_bytes(b"the first maker's")

    first = backup_mod.PlaybackHold(scratch_dsn)
    first.sole_maker()
    try:
        with pytest.raises(backup_mod.nb.Refused, match="another backup of this node is being made"):
            backup_mod.create(out_dir=tmp_path)
        # a person's too, beside a maker that does not wait for the music (B-244)
        with pytest.raises(backup_mod.nb.Refused, match="another backup of this node is being made"):
            backup_mod.create(out_dir=tmp_path, beside_music=True)
        assert part.read_bytes() == b"the first maker's" and made == []
    finally:
        first.close()
    # The first ended (its session closed, however it ended): the next is made, a dead job's part cleared
    assert backup_mod.create(out_dir=tmp_path) == {"name": "x.sbk"}
    assert made == [tmp_path] and not part.exists()
    # … and its own lock went with its session
    again = backup_mod.PlaybackHold(scratch_dsn)
    again.sole_maker()
    again.close()


def test_a_backup_a_person_starts_runs_beside_the_music_and_the_weekly_one_waits(
        backup_mod, scratch_dsn, tmp_path, monkeypatch):
    """B-214, his decision of 2026-12-01: the backend's session holds the
    playback lock while HQPlayer plays on this machine. A backup a person
    starts (`--now`: the Web UI's "Back up now", the launcher's "Create
    backup…", a hand-run CLI that says so) is made at once beside it; the
    weekly task's `backup create`, no flag, pauses and goes on at the stop."""
    import psycopg2
    import p2p_identity
    import backup_job
    key = _key()
    monkeypatch.setattr(p2p_identity, "load_signing_key", lambda _settings: key)
    monkeypatch.setattr(backup_mod, "node", lambda: {"username": "owner", "pubkey": "ab" * 32})
    monkeypatch.setattr(type(backup_mod.settings), "database_url", property(lambda self: scratch_dsn))
    monkeypatch.setattr(backup_mod, "build_identity", lambda: {"commit": "c" * 40, "build": "test"})
    monkeypatch.setattr(backup_mod, "pg_target", lambda: None)
    monkeypatch.setattr(backup_mod, "identity_dir", lambda: tmp_path)

    def made(out, *, wait_ok, **_kw):
        wait_ok()                       # between reads, as the writer asks
        return {"name": "x.sbk"}
    monkeypatch.setattr(backup_mod.nb, "create_backup", made)

    assert "--now" in backup_job._command()
    assert backup_task.CliRun.backup(None, None)._args == ["create", "--now"]
    assert backup_mod.parser().parse_args(["create", "--now"]).now
    assert not backup_mod.parser().parse_args(["create"]).now

    playing = psycopg2.connect(scratch_dsn)
    playing.autocommit = True
    playing.cursor().execute("SELECT pg_advisory_lock(%s)", (backup_mod.PLAYBACK_LOCK_KEY,))
    said: list = []
    weekly: dict = {}
    try:
        assert backup_mod.create(out_dir=tmp_path, beside_music=True,
                                 progress=lambda phase, **_f: said.append(phase)) == {"name": "x.sbk"}
        assert said == []
        paused = threading.Event()

        def progress(phase, **_f):
            if phase == "paused":
                paused.set()
        def run():
            try:
                weekly["r"] = backup_mod.create(out_dir=tmp_path, progress=progress)
            except BaseException as e:      # said by the assertions below, never lost with the thread
                weekly["e"] = e
                paused.set()
        job = threading.Thread(target=run)
        job.start()
        assert paused.wait(15) and "e" not in weekly, weekly
        job.join(0.5)
        assert job.is_alive() and weekly == {}
    finally:
        playing.close()                 # the music stops: the backend's session lets go
    job.join(15)
    assert weekly == {"r": {"name": "x.sbk"}}


@pytest.fixture
def two_makers(backup_mod, scratch_dsn, tmp_path, monkeypatch):
    """The weekly task's maker and a person's, each in a thread of its own
    named after it, writing as node_backup does between reads (a part file,
    each read asked of `wait_ok`, the part removed whatever ends it); the
    person's reads wait for `person_reads`; the music plays from the start."""
    import psycopg2
    import p2p_identity
    key = _key()
    monkeypatch.setattr(p2p_identity, "load_signing_key", lambda _settings: key)
    monkeypatch.setattr(backup_mod, "node", lambda: {"username": "owner", "pubkey": "ab" * 32})
    monkeypatch.setattr(type(backup_mod.settings), "database_url", property(lambda self: scratch_dsn))
    monkeypatch.setattr(backup_mod, "build_identity", lambda: {"commit": "c" * 40, "build": "test"})
    monkeypatch.setattr(backup_mod, "pg_target", lambda: None)
    monkeypatch.setattr(backup_mod, "identity_dir", lambda: tmp_path)
    nb = backup_mod.nb
    ns = type("Makers", (), {})()
    ns.person_reads, ns.person_fails, ns.said, ns.ended = threading.Event(), [], [], {}
    ns.paused, ns.as_it_pauses = threading.Event(), None

    def made(out, *, wait_ok, cancel, **_kw):
        who = threading.current_thread().name
        part = out / f"{who}{nb.PART_SUFFIX}"
        part.write_bytes(b"part")
        try:
            for _ in range(3):
                wait_ok()
                if cancel.event.is_set():
                    raise nb.Cancelled("backup cancelled")
                if who == "person":
                    assert ns.person_reads.wait(15)
                    if ns.person_fails:
                        raise nb.BackupError("pg_dump failed")
            final = out / f"{who}{nb.FILE_SUFFIX}"
            part.rename(final)
            return {"path": final, "size": 4, "sha256": "ab", "dump_size": 3}
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    monkeypatch.setattr(nb, "create_backup", made)

    def start(who, **kw):
        def progress(phase, **_f):
            ns.said.append((who, phase))
            if phase == "paused":
                if ns.as_it_pauses is not None:
                    ns.as_it_pauses()
                ns.paused.set()

        def run():
            try:
                ns.ended[who] = backup_mod.create(out_dir=tmp_path, progress=progress, **kw)
            except BaseException as e:      # said by the assertions, never lost with the thread
                ns.ended[who] = e
        t = threading.Thread(target=run, name=who, daemon=True)
        t.start()
        return t

    ns.start, ns.dir = start, tmp_path
    ns.files = lambda: sorted(p.name for p in tmp_path.iterdir()
                              if p.name.endswith((nb.PART_SUFFIX, nb.FILE_SUFFIX)))
    ns.playing = psycopg2.connect(scratch_dsn)
    ns.playing.autocommit = True
    ns.playing.cursor().execute("SELECT pg_advisory_lock(%s)", (backup_mod.PLAYBACK_LOCK_KEY,))

    ns.sessions = lambda **having: _sessions(ns.playing, **having)
    yield ns
    ns.person_reads.set()
    ns.playing.close()


def _sessions(conn, *, asks=None, holds=None) -> list:
    """The sessions that ask for the advisory lock `asks` and have not got it,
    or that hold `holds`."""
    with conn.cursor() as cur:
        cur.execute("SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted = %s AND classid = 0 "
                    "AND objid = %s AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
                    (asks is None, holds if asks is None else asks))
        return [pid for (pid,) in cur.fetchall()]


def test_a_persons_backup_takes_the_place_of_the_weekly_one_waiting_for_the_music(
        backup_mod, two_makers):
    """B-244, the design session's answer of 2026-12-01 to B-214's decision: a
    person's backup is made at once, also while the weekly one waits for the
    music — that one gives way (its part removed) and waits for the person's
    to end, whose file then stands for the week: the weekly task's result
    names it (and uploads the newest file). Both results say so."""
    m = two_makers
    weekly = m.start("weekly")
    assert m.paused.wait(15)
    assert m.files() == ["weekly.sbk.part"]
    person = m.start("person", beside_music=True)
    _wait_for(lambda: m.files() == ["person.sbk.part"])          # the weekly one gave way
    assert ("weekly", "gave_way") in m.said
    weekly.join(0.3)
    assert weekly.is_alive() and m.ended == {}                # it waits for the person's end
    m.person_reads.set()
    person.join(15)
    weekly.join(15)
    path = m.ended["person"]["path"]
    assert path.name == "person.sbk" and m.ended["person"]["took_place"] is True
    assert m.ended["weekly"] == {"path": path, "size": 4, "made_by_person": True}
    assert m.files() == ["person.sbk"]


def test_the_weekly_backup_is_made_after_all_when_the_one_in_its_place_ends_with_no_file(
        backup_mod, two_makers):
    m = two_makers
    m.person_fails.append(True)
    weekly = m.start("weekly")
    assert m.paused.wait(15)
    person = m.start("person", beside_music=True)
    _wait_for(lambda: m.files() == ["person.sbk.part"])
    m.paused.clear()
    m.person_reads.set()
    person.join(15)
    assert isinstance(m.ended["person"], backup_mod.nb.BackupError)
    assert m.paused.wait(15)                  # its own again, and the music still plays
    assert m.files() == ["weekly.sbk.part"]
    m.playing.close()
    weekly.join(15)
    assert m.ended["weekly"]["path"].name == "weekly.sbk"


def test_a_second_persons_backup_is_refused_while_one_takes_the_weekly_ones_place(
        backup_mod, two_makers):
    m = two_makers
    m.start("weekly")
    assert m.paused.wait(15)
    m.start("person", beside_music=True)
    _wait_for(lambda: m.files() == ["person.sbk.part"])
    with pytest.raises(backup_mod.nb.Refused, match="another backup of this node is being made"):
        backup_mod.create(out_dir=m.dir, beside_music=True)


def test_a_persons_backup_takes_the_place_of_a_weekly_one_as_that_one_says_it_pauses(backup_mod, two_makers):
    """B-650: a weekly one said "paused" and only then asked for the lock it
    waits on. A person's backup in between found nobody waiting and was
    refused; its signal, had it sent one, would have found no statement to
    end. Here all of it falls between the word and the wait."""
    m = two_makers
    person = []

    def in_between():
        person.append(m.start("person", beside_music=True))
        # Refused, or its signal sent: it asks for the making's lock after that
        _wait_for(lambda: "person" in m.ended or m.sessions(asks=backup_mod.MAKING_LOCK_KEY))
    m.as_it_pauses = in_between
    weekly = m.start("weekly")
    assert m.paused.wait(15)
    _wait_for(lambda: "person" in m.ended or m.files() == ["person.sbk.part"])
    m.person_reads.set()
    person[0].join(15)
    weekly.join(15)
    assert m.ended["person"]["took_place"] is True
    assert m.ended["weekly"] == {"path": m.ended["person"]["path"], "size": 4, "made_by_person": True}


def test_a_cancel_said_as_a_backup_pauses_ends_it_while_the_music_plays(backup_mod, two_makers, scratch_dsn,
                                                                         monkeypatch):
    """B-650: such a Cancel found no statement to end, and the wait began
    after it, for as long as the music played. It ends the maker, and in the
    server its session, so the next backup is made beside the same music."""
    m = two_makers
    listen = psycopg2.connect(scratch_dsn)
    listen.autocommit = True
    listen.cursor().execute(f"LISTEN {backup_mod.MAKING_CHANNEL}")
    held = []                           # who holds the making as each word of it is about to be said

    class Watched(psycopg2.extensions.cursor):
        def execute(self, statement, params=None):
            if "pg_notify" in statement:
                held.append(m.sessions(holds=backup_mod.MAKING_LOCK_KEY))
            return super().execute(statement, params)
    connect = psycopg2.connect
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **kw: connect(*a, cursor_factory=Watched, **kw))
    token = backup_mod.nb.CancelToken()
    m.as_it_pauses = token.request
    weekly = m.start("weekly", cancel=token)
    weekly.join(15)
    assert isinstance(m.ended.get("weekly"), backup_mod.nb.Cancelled)
    assert m.files() == [] and m.sessions(asks=backup_mod.PLAYBACK_LOCK_KEY) == []
    _wait_for(lambda: listen.poll() or len(listen.notifies) == 2)
    assert [n.payload for n in listen.notifies] == ["made", "ended"]
    assert len(held) == 2 and len(held[0]) == 1 and held[1] == []        # let go before it is said
    listen.close()
    m.person_reads.set()
    m.start("person", beside_music=True).join(15)
    assert m.ended["person"]["path"].name == "person.sbk" and "took_place" not in m.ended["person"]


def test_a_cancel_ends_the_wait_where_the_server_takes_no_more_connections(backup_mod, two_makers, monkeypatch,
                                                                           caplog):
    m = two_makers

    def refused(self, last):
        raise psycopg2.OperationalError("sorry, too many clients already")
    monkeypatch.setattr(backup_mod.LockSession, "_end_in_server", refused)
    token = backup_mod.nb.CancelToken()
    m.as_it_pauses = token.request
    m.start("weekly", cancel=token).join(15)
    assert isinstance(m.ended.get("weekly"), backup_mod.nb.Cancelled) and m.files() == []
    assert "was not ended in the server: sorry, too many clients already" in caplog.text
    # What stayed there holds the making's lock, and shows itself paused still
    m.person_reads.set()
    m.start("person", beside_music=True).join(15)
    assert m.ended["person"]["took_place"] is True


def test_a_signal_of_nobody_that_takes_the_place_leaves_the_weekly_one_waiting(backup_mod, two_makers):
    """A person's backup that signalled the weekly one and was cancelled
    itself before that one looked: the place is its own still. It took the
    signal for a Cancel of its own and ended with no backup."""
    m = two_makers
    weekly = m.start("weekly")
    _wait_for(lambda: m.sessions(asks=backup_mod.PLAYBACK_LOCK_KEY))
    (pid,) = m.sessions(asks=backup_mod.PLAYBACK_LOCK_KEY)
    m.playing.cursor().execute("SELECT pg_cancel_backend(%s)", (pid,))
    m.playing.cursor().execute("SELECT pg_advisory_unlock(%s)", (backup_mod.PLAYBACK_LOCK_KEY,))
    weekly.join(15)
    assert m.ended["weekly"]["path"].name == "weekly.sbk" and "made_by_person" not in m.ended["weekly"]


def test_a_persons_backup_is_refused_beside_a_weekly_one_that_goes_on_after_the_music(backup_mod, scratch_dsn):
    playing = psycopg2.connect(scratch_dsn)
    playing.autocommit = True
    playing.cursor().execute("SELECT pg_advisory_lock(%s)", (backup_mod.PLAYBACK_LOCK_KEY,))
    weekly, person = backup_mod.PlaybackHold(scratch_dsn), backup_mod.PlaybackHold(scratch_dsn)
    said = []

    def asks():
        try:
            said.append(person.sole_maker(person=True))
        except backup_mod.nb.Refused as e:
            said.append(str(e))
    try:
        weekly.sole_maker()
        weekly.wait(on_pause=playing.close)                    # the music stops: it goes on
        t = threading.Thread(target=asks, daemon=True)
        t.start()
        t.join(15)
        assert said == ["another backup of this node is being made — wait for it to end"]
    finally:
        weekly.close()
        person.close()


def test_a_weekly_maker_the_music_let_go_gives_way_at_its_next_read(backup_mod, scratch_dsn):
    """A person's backup decided on a weekly one waiting for the music, whose
    wait ended meanwhile (the music stopped): its cancel lands nowhere, and
    the maker gives way at its next read all the same — the supersede lock
    is what it reads."""
    import psycopg2
    person = psycopg2.connect(scratch_dsn)
    person.autocommit = True
    hold = backup_mod.PlaybackHold(scratch_dsn)
    try:
        hold.wait()                                         # nobody plays, nobody takes its place
        person.cursor().execute("SELECT pg_advisory_lock(%s)", (backup_mod.SUPERSEDE_LOCK_KEY,))
        with pytest.raises(backup_mod._GaveWay):
            hold.wait()
    finally:
        hold.close()
        person.close()


def test_a_maker_giving_way_takes_the_persons_late_signal_for_none_and_its_own_cancel(
        backup_mod, scratch_dsn):
    """The person's cancel may land on the maker that gave way at its next
    read, inside its wait for the person's end: that wait is asked again —
    only the maker's own Cancel ends it."""
    import psycopg2
    person = psycopg2.connect(scratch_dsn)
    person.autocommit = True
    person.cursor().execute("SELECT pg_advisory_lock(%s)", (backup_mod.SUPERSEDE_LOCK_KEY,))
    hold = backup_mod.PlaybackHold(scratch_dsn)
    ended = {}
    try:
        hold.sole_maker()
        pid = hold._session.pid

        def give():
            try:
                hold.give_place()
                ended["r"] = "its making's lock again"
            except BaseException as e:
                ended["r"] = e
        t = threading.Thread(target=give, daemon=True)
        t.start()
        _wait_for(lambda: _sessions(person, asks=backup_mod.SUPERSEDE_LOCK_KEY) == [pid])
        cur = person.cursor()
        cur.execute("SELECT pg_cancel_backend(%s)", (pid,))      # the person's late signal
        t.join(0.3)
        assert t.is_alive() and ended == {}
        _wait_for(lambda: _sessions(person, asks=backup_mod.SUPERSEDE_LOCK_KEY) == [pid])
        person.close()                                         # the person's backup ends
        t.join(15)
        assert ended == {"r": "its making's lock again"}

        # … and its own Cancel ends that wait
        person = psycopg2.connect(scratch_dsn)
        person.autocommit = True
        person.cursor().execute("SELECT pg_advisory_lock(%s)", (backup_mod.SUPERSEDE_LOCK_KEY,))
        ended.clear()
        t = threading.Thread(target=give, daemon=True)
        t.start()
        _wait_for(lambda: _sessions(person, asks=backup_mod.SUPERSEDE_LOCK_KEY) == [pid])
        hold.cancel()
        t.join(15)
        assert isinstance(ended["r"], backup_mod.nb.Cancelled)
    finally:
        hold.close()
        person.close()


def test_the_result_says_the_person_s_backup_took_the_weekly_ones_place(backup_mod, capsys):
    path = backup_mod.Path("/x/a.sbk")
    backup_mod.JsonProgress().done({"path": path, "size": 10, "sha256": "ab", "dump_size": 9,
                                    "took_place": True})
    assert json.loads(capsys.readouterr().out) == {
        "phase": "done", "path": "/x/a.sbk", "name": "a.sbk", "size": 10, "sha256": "ab",
        "dump_size": 9, "took_place": True}
    backup_mod.HumanProgress().done({"path": path, "size": 10, "sha256": "ab", "dump_size": 9,
                                     "took_place": True})
    assert "took the place of the backup that was waiting" in capsys.readouterr().out
    backup_mod.HumanProgress().done({"path": path, "size": 10, "made_by_person": True})
    out = capsys.readouterr().out
    assert "a person started in this one's place" in out and "/x/a.sbk  10 bytes" in out
    assert "in the place of the weekly backup" in backup_task.describe_event(
        {"phase": "done", "name": "a.sbk", "size": 10, "took_place": True}, "Backup")


def _wait_for(cond, timeout=15):
    import time
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


# ── Why a command ended (OWNER-DATA-1, E9) ─────────────────────────────────

import errno  # noqa: E402
import os  # noqa: E402

import psycopg2  # noqa: E402

NO_ROOM = OSError(errno.ENOSPC, "No space left on device")


def _raises(e):
    def run(*_a, **_k):
        raise e
    return run


def _at(where: str) -> OSError:
    return PermissionError(errno.EACCES, "Permission denied", where)


@pytest.fixture
def commands(backup_mod, monkeypatch, tmp_path):
    """Each command as it ends when its work raises: (its arguments, where to
    make its work raise, what it was doing to which path)."""
    import life_merge
    import share
    monkeypatch.setattr(backup_mod, "held_seeds", lambda to: [b"s" * 32])
    monkeypatch.setattr(backup_mod, "_share_exporter", lambda: ({}, None))
    monkeypatch.setattr(backup_mod.settings, "backup_dir", str(tmp_path / "backups"))
    monkeypatch.setattr(backup_mod.settings, "export_dir", str(tmp_path / "exports"))

    class Target:
        def connect(self): return self
        def close(self): pass
    monkeypatch.setattr(backup_mod, "pg_target", lambda *_a: Target())
    given = str(tmp_path / "a.sbk")
    return {
        "create": (["create"], backup_mod, "create", "written", str(tmp_path / "backups")),
        "create into a folder": (["create", "--out", str(tmp_path)], backup_mod, "create", "written", str(tmp_path)),
        "export": (["export"], share, "export_file", "written", str(tmp_path / "exports")),
        "import": (["import", given], share, "apply_import", "read", given),
        "import's plan": (["import", given, "--dry-run"], share, "plan_import", "read", given),
        "merge": (["merge", given], life_merge, "merge_backup", "read", given),
    }


COMMANDS = ("create", "create into a folder", "export", "import", "import's plan", "merge")


@pytest.mark.parametrize("name", COMMANDS)
def test_a_command_the_system_refuses_says_why_and_which_file(backup_mod, commands, monkeypatch, capsys, name):
    """A full disk or a folder it may not write was a traceback in the log and
    "the backup did not finish" on the page."""
    argv, module, work, act, path = commands[name]
    beside = os.path.join(path, "x.part") if act == "written" else path
    for e, said in ((NO_ROOM, f"The backup file could not be {act}: No space left on device: {path}"),
                    (_at(beside), f"The backup file could not be {act}: Permission denied: {path}"),
                    # another file is named, never taken for the backup
                    (_at("/etc/other"), "Permission denied: /etc/other"),
                    (psycopg2.OperationalError("connection refused\nIs the server running?"),
                     "database: connection refused"),
                    (backup_mod.nb.Refused("not this one"), "not this one")):
        monkeypatch.setattr(module, work, _raises(e))
        args = backup_mod.parser().parse_args([*argv, "--progress-json"])
        run = {"create": backup_mod._cmd_create, "export": backup_mod._cmd_export,
               "import": backup_mod._cmd_import, "merge": backup_mod._cmd_merge}[args.cmd]
        assert run(args) == 1
        assert json.loads(capsys.readouterr().out.strip()) == {"phase": "error", "message": said}


@pytest.mark.parametrize("name", COMMANDS)
def test_a_command_that_was_cancelled_says_so_and_no_failure(backup_mod, commands, monkeypatch, capsys, name):
    argv, module, work, _act, _path = commands[name]
    monkeypatch.setattr(module, work, _raises(backup_mod.nb.Cancelled("cancelled")))
    args = backup_mod.parser().parse_args([*argv, "--progress-json"])
    assert {"create": backup_mod._cmd_create, "export": backup_mod._cmd_export,
            "import": backup_mod._cmd_import, "merge": backup_mod._cmd_merge}[args.cmd](args) == 1
    assert json.loads(capsys.readouterr().out.strip()) == {"phase": "cancelled"}


@pytest.mark.parametrize("argv", [["restore"], ["inspect"]])
def test_a_file_that_is_not_there_ends_a_restore_with_words(backup_mod, monkeypatch, tmp_path, argv):
    monkeypatch.setattr("serving.hold_secrets", lambda: set())
    monkeypatch.setattr(backup_mod, "held_seeds", lambda to: [b"s" * 32])
    missing = tmp_path / "gone.sbk"
    with pytest.raises(SystemExit) as end:
        backup_mod.main([*argv, str(missing)])
    assert end.value.code == f"error: The backup file could not be read: No such file or directory: {missing}"
