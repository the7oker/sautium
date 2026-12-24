"""ListenBrainz for the person (LB-USER-1): their history imported
(backend/listenbrainz_history.py) and Sautium's listens submitted
(backend/listenbrainz_submit.py), on a real PostgreSQL built from the
migrations, against a FAKE ListenBrainz — an HTTP server on loopback that
speaks the API's routes (validate-token, listens, the export, submit-listens)
with its rate-limit headers. No call leaves the machine; the tokens are made
here.

- the export: asked once at the first sync, waited for on ListenBrainz's
  schedule, a restart resuming the same one (never a second), one the person
  asked for on the site adopted when it is the whole history, a failed one
  ending the session; the ZIP read line by line and removed, deleted on
  ListenBrainz's side;
- the walk after it: down to the watermark minus the late window, paged,
  this node's own listens (and what it submitted) left out;
- Remove takes ListenBrainz's listens alone and reopens the other history;
- the outbox: the switch gates it, `single` and `import`, a 429 waits
  ListenBrainz's Reset-In, a 401 keeps the listens for the next token, a 5xx
  keeps them for the next event, a 400 drops the one listen refused;
- the token is in no log line (and, with Last.fm's session key, in no
  support bundle).
"""

import io
import json
import logging
import re
import sys
import threading
import uuid
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("httpx")

import listenbrainz_api  # noqa: E402
import listenbrainz_auth  # noqa: E402
import listenbrainz_history  # noqa: E402
import listenbrainz_submit  # noqa: E402

TOKEN = "lbu1-" + uuid.uuid4().hex
OTHER_TOKEN = "lbu1-" + uuid.uuid4().hex
NAME = "Listener"
# Yesterday at 18:00 UTC: the walk's top is the real clock, and a sync reads
# only LATE_WINDOW behind the watermark
T0 = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0)
REC = "33333333-3333-4333-8333-333333333333"
MAPPED = "44444444-4444-4444-8444-444444444444"
ARTIST_MBID = "11111111-1111-4111-8111-111111111111"
RELEASE = "55555555-5555-4555-8555-555555555555"


# ---------------------------------------------------------------------------
# A listen as ListenBrainz writes it, and its export
# ---------------------------------------------------------------------------

def _lb(minutes, title=None, artist="Sade", recording=None, mapped=None, seconds=0):
    md = {"artist_name": artist, "track_name": title or f"Song {minutes}", "release_name": "Love Deluxe",
          "additional_info": {"recording_mbid": recording} if recording else {}}
    if mapped:
        md["mbid_mapping"] = {"recording_mbid": mapped, "artist_mbids": [ARTIST_MBID]}
    at = (T0 + timedelta(minutes=minutes, seconds=seconds)).timestamp()
    return {"listened_at": int(at), "track_metadata": md, "recording_msid": str(uuid.uuid4())}


def _archive(listens):
    """The export's ZIP: a member a month, a line a listen (`listened_at` a
    float there), and the members that are not listens."""
    months = defaultdict(list)
    for x in listens:
        at = datetime.fromtimestamp(x["listened_at"], tz=timezone.utc)
        months[(at.year, at.month)].append({**x, "listened_at": float(x["listened_at"]) + 0.25,
                                            "inserted_at": float(x["listened_at"]) + 1})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("user.json", "{}")
        zf.writestr("feedback.jsonl", "")
        for (y, m), rows in months.items():
            zf.writestr(f"listens/{y}/{m}.jsonl",
                        "\n".join(json.dumps(r) for r in rows) + "\nnot json\n\n")
    return buf.getvalue()


def test_a_listen_reads_the_clients_mbids_before_the_mapping():
    item = listenbrainz_history.item(_lb(0, recording=REC, mapped=MAPPED))
    assert item == {"played_at": T0, "artist": "Sade", "title": "Song 0", "album": "Love Deluxe",
                    "artist_mbid": ARTIST_MBID, "album_mbid": None, "track_mbid": None,
                    "recording_mbid": REC}
    assert listenbrainz_history.item(_lb(0, mapped=MAPPED))["recording_mbid"] == MAPPED
    assert listenbrainz_history.item(_lb(0, recording="not-a-uuid"))["recording_mbid"] is None
    nameless = _lb(0)
    nameless["track_metadata"]["track_name"] = " "
    assert listenbrainz_history.item(nameless) is None
    assert listenbrainz_history.item({"listened_at": True, "track_metadata": {}}) is None
    assert listenbrainz_history.item({**_lb(0), "listened_at": 10 ** 20}) is None     # no clock reads it


def test_an_export_is_read_member_by_member_its_other_lines_passed_over(tmp_path):
    path = tmp_path / "e.zip"
    path.write_bytes(_archive([_lb(0), _lb(10), _lb(60 * 24 * 40)]))
    got = list(listenbrainz_history.export_lines(path))
    assert sorted(i["played_at"] for i in got) == [T0, T0 + timedelta(minutes=10),
                                                   T0 + timedelta(days=40)]


# ---------------------------------------------------------------------------
# The fake ListenBrainz
# ---------------------------------------------------------------------------

class FakeListenBrainz:
    def __init__(self):
        self.users = {TOKEN: NAME, OTHER_TOKEN: NAME}
        self.history = []
        self.exports = {}
        self.next_id = 7
        self.calls = []
        self.answers = defaultdict(list)       # (method, path) → [(status, headers, body)]
        self.submitted = []
        self.refuse_titles = set()             # a listen of one of these is a 400

    def public(self, e):
        return {k: v for k, v in e.items() if not k.startswith("_")}

    def add_export(self, status="waiting", script=(), start_time=None, end_time=None, archive=b""):
        eid, self.next_id = self.next_id, self.next_id + 1
        self.exports[eid] = {"export_id": eid, "status": status, "type": "export_all_user_data",
                             "start_time": start_time, "end_time": end_time,
                             "_script": list(script), "_archive": archive}
        return eid

    def handle(self, method, path, query, body, auth):
        self.calls.append((method, path, query, body))
        if self.answers[(method, path)]:
            return self.answers[(method, path)].pop(0)
        token = auth[len("Token "):] if auth and auth.startswith("Token ") else None
        user = self.users.get(token)
        if path == "/1/validate-token":
            return 200, {}, {"code": 200, "valid": user is not None, "user_name": user}
        if path.startswith("/1/user/") and path.endswith("/listens"):
            rows = [x for x in self.history
                    if ("max_ts" not in query or x["listened_at"] < int(query["max_ts"][0]))
                    and ("min_ts" not in query or x["listened_at"] > int(query["min_ts"][0]))]
            rows.sort(key=lambda x: x["listened_at"], reverse=True)
            rows = rows[:int(query.get("count", ["25"])[0])]
            return 200, {}, {"payload": {"count": len(rows), "listens": rows, "user_id": NAME}}
        if user is None:
            return 401, {}, {"code": 401, "error": "You need to provide an Authorization header."}
        if method == "POST" and path == "/1/export/":
            if any(e["status"] in ("waiting", "in_progress") for e in self.exports.values()):
                return 400, {}, {"code": 400, "error": "An export is already in progress."}
            eid = self.add_export(script=self.script, end_time=body.get("end_time"),
                                  archive=self.archive)
            return 200, {}, self.public(self.exports[eid])
        if path == "/1/export/list":
            return 200, {}, [self.public(e) for e in sorted(self.exports.values(),
                                                            key=lambda e: -e["export_id"])]
        if path.startswith("/1/export/"):
            parts = path.split("/")
            e = self.exports.get(int(parts[3]))
            if e is None:
                return 404, {}, {"code": 404, "error": "Export not found"}
            if len(parts) == 4:
                if e["_script"]:
                    e["status"] = e["_script"].pop(0)
                return 200, {}, self.public(e)
            if parts[4] == "download":
                return 200, {"Content-Type": "application/zip"}, e["_archive"]
            if parts[4] == "delete":
                del self.exports[e["export_id"]]
                return 200, {}, {"success": True}
        if path == "/1/submit-listens":
            if any(x["track_metadata"]["track_name"] in self.refuse_titles for x in body["payload"]):
                return 400, {}, {"code": 400, "error": "Value for key listened_at is too low."}
            self.submitted.append((body["listen_type"], body["payload"]))
            return 200, {}, {"status": "ok"}
        return 404, {}, {"code": 404, "error": "no such route"}


@pytest.fixture
def fake(monkeypatch):
    lb = FakeListenBrainz()
    lb.script, lb.archive = ["in_progress", "completed"], b""

    class Handler(BaseHTTPRequestHandler):
        def _serve(self, method):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            status, headers, body = lb.handle(method, url.path, parse_qs(url.query),
                                              json.loads(raw) if raw else {},
                                              self.headers.get("Authorization"))
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            headers = {"Content-Type": "application/json", "X-RateLimit-Remaining": "50",
                       "X-RateLimit-Reset-In": "10", **headers}
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._serve("GET")

        def do_POST(self):
            self._serve("POST")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(listenbrainz_api, "API_ROOT", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(listenbrainz_api, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(listenbrainz_api, "_paused_until", 0.0)
    yield lb
    server.shutdown()
    server.server_close()


@pytest.fixture
def node(scratch_dsn, fake, monkeypatch, tmp_path, caplog):
    import db_pool
    from routers import settings as settings_router
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda *a, **k: None)
    monkeypatch.setattr(listenbrainz_history, "_notify", lambda: None)
    monkeypatch.setattr(listenbrainz_history, "_ask_delay", lambda asked: 0.01)
    monkeypatch.setattr(listenbrainz_history, "EXPORT_DIR", tmp_path / "spool")
    monkeypatch.setattr(listenbrainz_submit, "_version", "9.9.9")
    # The process's connected flag, put back after the test: a test of the
    # tracker later in this process reads it
    monkeypatch.setattr(listenbrainz_auth, "_held", False)
    listenbrainz_history._cancel.clear()   # start() clears it; these tests call _run directly
    listenbrainz_history._again["reason"] = None
    monkeypatch.setattr(listenbrainz_history, "_closed", False)
    monkeypatch.setattr(listenbrainz_history, "_session", {"gen": -1})
    caplog.set_level(logging.DEBUG)
    conn = psycopg2.connect(scratch_dsn, options="-c timezone=UTC")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE listenbrainz_import, listenbrainz_outbox, lastfm_import, "
                    "pending_scrobble_artists, pending_scrobbles, tracks, artists, albums CASCADE")
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'listenbrainz.%%' OR key LIKE 'lastfm.%%'")
    listenbrainz_auth.connect(TOKEN, NAME, submit=False)
    yield conn
    for t in threading.enumerate():
        if t.name in ("listenbrainz-history", "listenbrainz-now"):
            t.join(10)
    # The token rides one header and nothing else: no log line, no URL, no body.
    # The test's own lines and its fixtures': caplog.records is this phase's alone
    said = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]
    lines = "\n".join(r.getMessage() for r in said)
    assert said and TOKEN not in lines and OTHER_TOKEN not in lines
    # Nor does a line that may go to Support name the account: its name opens
    # a public listening history (H8 of PRECHECK-1). httpx's request lines the
    # node's logging leaves out itself (tests/test_log_content.py)
    assert not [r.getMessage() for r in said
                if r.levelno >= logging.INFO and r.name != "httpx" and re.search(rf"\b{NAME}\b", r.getMessage(), re.I)]
    assert TOKEN not in json.dumps(fake.calls) and OTHER_TOKEN not in json.dumps(fake.calls)
    conn.close()
    pool.closeall()


def _waiting(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT played_at, recording_mbid::text, source::text FROM pending_scrobbles "
                    "ORDER BY played_at")
        return cur.fetchall()


def _import_row(conn):
    with conn.cursor() as cur:
        cur.execute("""SELECT watermark_at, export_id, export_state::text, walk_top_at, last_error
                         FROM listenbrainz_import WHERE username = %s""", (NAME.lower(),))
        return cur.fetchone()


def _asked(fake, method, prefix):
    return [c for c in fake.calls if c[0] == method and c[1].startswith(prefix)]


def _created(fake):
    return [c for c in fake.calls if c[:2] == ("POST", "/1/export/")]


def _own_listen(conn, at):
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'own')", (track,))
        cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at, duration_listened,
                                                      completed, skipped)
                       VALUES (%s, %s, %s, 200, TRUE, FALSE)""", (track, at, at + timedelta(minutes=3)))
    return track


# ---------------------------------------------------------------------------
# The import
# ---------------------------------------------------------------------------

def test_the_first_sync_reads_the_whole_history_through_one_export_and_removes_it(node, fake):
    # This node played minute 30 and submitted it; the history has it back
    _own_listen(node, T0 + timedelta(minutes=30, seconds=-1))
    exported = [_lb(0, recording=REC), _lb(10, mapped=MAPPED), _lb(20), _lb(30)]
    fake.archive = _archive(exported)
    # One that reached ListenBrainz after the export's top (an offline player's)
    fake.history = exported + [_lb(40)]

    listenbrainz_history._run(NAME.lower(), "connected")

    assert _waiting(node) == [(T0, REC, "listenbrainz"), (T0 + timedelta(minutes=10), MAPPED, "listenbrainz"),
                              (T0 + timedelta(minutes=20), None, "listenbrainz"),
                              (T0 + timedelta(minutes=40), None, "listenbrainz")]
    created = _created(fake)
    assert len(created) == 1 and abs(created[0][3]["end_time"] - datetime.now(timezone.utc).timestamp()) < 60
    assert len([c for c in fake.calls if c[1] == "/1/export/7"]) == 2
    assert len(_asked(fake, "GET", "/1/export/7/download")) == 1
    assert fake.exports == {}                                  # deleted on ListenBrainz's side
    assert list(listenbrainz_history.EXPORT_DIR.iterdir()) == []      # the ZIP removed once placed
    watermark, export_id, state, walk_top, error = _import_row(node)
    assert watermark is not None and export_id is None and state is None and walk_top is None
    assert error is None
    # The walk after the export read by max_ts, newest first
    assert _asked(fake, "GET", "/1/user/")[0][2]["max_ts"]
    assert listenbrainz_history.status()["waiting"] == 4


def test_the_waiter_outlasts_a_lost_answer_and_a_download_cut_short(node, fake):
    """An answer that is not about the export (a 502, a 429) is one more ask
    on the schedule, never the session's end; a download cut short leaves no
    part of the person's listens on disk and is asked again."""
    fake.archive = _archive([_lb(0)])
    fake.script = ["in_progress", "in_progress", "completed"]
    fake.answers[("GET", "/1/export/7")] += [(502, {}, {"code": 502, "error": "bad gateway"}),
                                             (429, {"X-RateLimit-Reset-In": "0.1"}, {"code": 429})]
    fake.answers[("GET", "/1/export/7/download")].append((503, {}, {"code": 503, "error": "down"}))

    listenbrainz_history._run(NAME.lower(), "connected")

    assert [w[0] for w in _waiting(node)] == [T0]
    assert len(_asked(fake, "GET", "/1/export/7/download")) == 2
    assert list(listenbrainz_history.EXPORT_DIR.iterdir()) == []
    assert _import_row(node)[0] is not None and _import_row(node)[4] is None


def test_a_cancelled_session_writes_no_export_back(node):
    with node.cursor() as cur:
        cur.execute("INSERT INTO listenbrainz_import (username) VALUES (%s)", (NAME.lower(),))
    listenbrainz_history._cancel.set()
    with pytest.raises(listenbrainz_history._Stopped):
        listenbrainz_history._save_export(NAME.lower(), {"export_id": 9, "status": "waiting"})
    assert _import_row(node)[1] is None


def test_a_restart_while_the_export_is_prepared_resumes_it_and_asks_for_no_second(node, fake):
    eid = fake.add_export(status="in_progress", script=["completed"], end_time=int(T0.timestamp()) + 7200,
                          archive=_archive([_lb(0)]))
    with node.cursor() as cur:
        cur.execute("""INSERT INTO listenbrainz_import (username, export_id, export_state, export_top_at,
                                                        export_asked)
                       VALUES (%s, %s, 'in_progress', %s, 5)""",
                    (NAME.lower(), eid, T0 + timedelta(hours=2)))

    listenbrainz_history._run(NAME.lower(), "resume")

    assert _created(fake) == []
    assert [w[0] for w in _waiting(node)] == [T0]
    assert _import_row(node)[0] is not None


def test_an_export_asked_for_on_the_site_is_taken_when_it_is_the_whole_history(node, fake):
    end = int((T0 + timedelta(hours=1)).timestamp())
    fake.add_export(status="waiting", script=["completed"], end_time=end, archive=_archive([_lb(0)]))

    listenbrainz_history._run(NAME.lower(), "connected")

    assert len(_created(fake)) == 1          # refused: one at a time
    assert [w[0] for w in _waiting(node)] == [T0]
    assert _import_row(node)[0] is not None


def test_an_export_of_a_part_of_the_history_is_not_taken_for_the_whole(node, fake):
    fake.add_export(status="waiting", start_time=int(T0.timestamp()), end_time=int(T0.timestamp()) + 60)

    listenbrainz_history._run(NAME.lower(), "connected")

    watermark, export_id, _, _, error = _import_row(node)
    assert watermark is None and export_id is None and "another export" in error
    assert _waiting(node) == [] and _asked(fake, "GET", "/1/user/") == []


def test_a_failed_export_ends_the_session_and_the_next_sync_asks_anew(node, fake):
    fake.script = ["failed"]
    listenbrainz_history._run(NAME.lower(), "connected")
    watermark, export_id, state, _, error = _import_row(node)
    assert (watermark, export_id, state) == (None, None, None) and "could not prepare" in error

    fake.script, fake.archive = ["completed"], _archive([_lb(0)])
    listenbrainz_history._run(NAME.lower(), "sync")
    assert len(_created(fake)) == 2
    assert [w[0] for w in _waiting(node)] == [T0]


def test_a_later_sync_walks_the_listens_down_to_the_late_window(node, fake, monkeypatch):
    monkeypatch.setattr(listenbrainz_api, "PAGE_SIZE", 2)
    watermark = T0 - timedelta(days=3)
    with node.cursor() as cur:
        cur.execute("INSERT INTO listenbrainz_import (username, watermark_at) VALUES (%s, %s)",
                    (NAME.lower(), watermark))
    # Two listens in one second, split by a page; one older than the window
    fake.history = [_lb(0), _lb(10), _lb(20), _lb(20, title="Twin", seconds=0),
                    _lb(-60 * 24 * 20, title="Long ago")]

    listenbrainz_history._run(NAME.lower(), "sync")

    assert _created(fake) == []
    assert [w[0] for w in _waiting(node)] == [T0, T0 + timedelta(minutes=10),
                                             T0 + timedelta(minutes=20), T0 + timedelta(minutes=20)]
    walked = [int(c[2]["max_ts"][0]) for c in _asked(fake, "GET", "/1/user/")]
    assert walked == sorted(walked, reverse=True) and len(walked) >= 3
    new_watermark = _import_row(node)[0]
    assert new_watermark > watermark and _import_row(node)[3] is None


def test_disconnect_while_the_export_is_prepared_ends_the_wait_and_writes_nothing(node, fake, monkeypatch):
    monkeypatch.setattr(listenbrainz_history, "_ask_delay", lambda asked: 30.0)
    fake.script = ["in_progress"] * 5
    assert listenbrainz_history.start("connected")
    deadline = datetime.now() + timedelta(seconds=10)
    while not _created(fake) and datetime.now() < deadline:
        threading.Event().wait(0.02)
    listenbrainz_history.stop()
    listenbrainz_auth.disconnect()
    for t in threading.enumerate():
        if t.name == "listenbrainz-history":
            t.join(5)
            assert not t.is_alive()
    assert _import_row(node) is None and _waiting(node) == []


def test_remove_takes_listenbrainz_listens_alone_and_reopens_the_other_history(node, monkeypatch):
    import lastfm_history
    said = []
    monkeypatch.setattr(lastfm_history, "stop", lambda close=False: said.append(("stop", close)))
    monkeypatch.setattr(lastfm_history, "reopen", said.append)
    track = _own_listen(node, T0 - timedelta(days=2))
    with node.cursor() as cur:
        cur.execute("""INSERT INTO listening_history (track_id, started_at, completed, source)
                       VALUES (%s, %s, TRUE, 'lastfm'), (%s, %s, TRUE, 'listenbrainz')""",
                    (track, T0, track, T0 + timedelta(hours=1)))
        cur.execute("INSERT INTO lastfm_import (username, watermark_at) VALUES ('vale', %s)", (T0,))
        cur.execute("INSERT INTO listenbrainz_import (username, watermark_at) VALUES (%s, %s)",
                    (NAME.lower(), T0))

    removed = listenbrainz_history.remove_imported()

    assert removed["listens"] == 1
    with node.cursor() as cur:
        cur.execute("SELECT source::text FROM listening_history ORDER BY started_at")
        assert cur.fetchall() == [("sautium",), ("lastfm",)]
        cur.execute("SELECT (SELECT watermark_at FROM lastfm_import), "
                    "(SELECT watermark_at FROM listenbrainz_import)")
        assert cur.fetchone() == (None, None)
    # The other's session stopped before the removal took the lock, reopened after it
    assert said == [("stop", True), "the other history removed"]


def test_removing_the_lastfm_history_reopens_this_one(node, monkeypatch):
    import lastfm_history
    reopened = []
    monkeypatch.setattr(listenbrainz_history, "stop", lambda close=False: reopened.append(("stop", close)))
    monkeypatch.setattr(listenbrainz_history, "reopen", reopened.append)
    monkeypatch.setattr(lastfm_history, "_notify", lambda: None)
    with node.cursor() as cur:
        cur.execute("""INSERT INTO listenbrainz_import (username, watermark_at, walk_top_at, walk_cursor_at)
                       VALUES (%s, %s, %s, %s)""", (NAME.lower(), T0, T0, T0))

    lastfm_history.remove_imported()

    assert _import_row(node)[0] is None and _import_row(node)[3] is None
    assert reopened == [("stop", True), "the other history removed"]


def test_removing_the_other_history_brings_back_the_listen_it_held(node, fake, monkeypatch):
    """One listen in both histories was kept under Last.fm's, placed first;
    ListenBrainz's copy was left out as that listen. Removing Last.fm's
    history reopens this one, which reads its whole history again: the
    listen comes back under ListenBrainz."""
    import lastfm_history
    monkeypatch.setattr(lastfm_history, "_notify", lambda: None)
    fake.archive = _archive([_lb(0)])
    track = _own_listen(node, T0 - timedelta(days=2))
    with node.cursor() as cur:
        cur.execute("""INSERT INTO listening_history (track_id, started_at, completed, source)
                       VALUES (%s, %s, TRUE, 'lastfm')""", (track, T0))
        cur.execute("INSERT INTO listenbrainz_import (username, watermark_at) VALUES (%s, %s)",
                    (NAME.lower(), T0 + timedelta(days=1)))

    lastfm_history.remove_imported()
    for t in threading.enumerate():
        if t.name == "listenbrainz-history":
            t.join(10)

    assert _waiting(node) == [(T0, None, "listenbrainz")]
    assert len(_created(fake)) == 1


def test_a_removal_that_fails_holds_no_start_back(node, monkeypatch):
    from canon import scrobbles
    import lastfm_history

    def broken(cur, source):
        raise RuntimeError("the disk is full")
    monkeypatch.setattr(scrobbles, "remove_source", broken)
    monkeypatch.setattr(lastfm_history, "_closed", False)
    with pytest.raises(RuntimeError):
        listenbrainz_history.remove_imported()
    assert listenbrainz_history._closed is False and lastfm_history._closed is False


def test_a_start_while_a_removal_runs_waits_for_its_end(node, monkeypatch):
    begun = []
    monkeypatch.setattr(listenbrainz_history, "_run", lambda user, reason: begun.append(reason))
    listenbrainz_history.stop(close=True)
    assert listenbrainz_history.start("sync")       # taken, not begun
    assert begun == []
    listenbrainz_history.opened()
    for t in threading.enumerate():
        if t.name == "listenbrainz-history":
            t.join(5)
    assert begun == ["sync"]
    listenbrainz_history._state["running"] = False


def test_lastfms_budget_counts_its_own_waiting_rows_alone(node):
    import lastfm_history
    with node.cursor() as cur:
        _wait_rows(cur, 3)
    assert lastfm_history._pending_rows() == 0


def _wait_rows(cur, n):
    from canon import scrobbles
    scrobbles.enter_waiting_room(cur, [listenbrainz_history.item(_lb(m)) for m in range(n)], "listenbrainz")


def test_the_status_asks_never_outgrow_their_cap():
    for asked in (0, 5, 2000, 10 ** 6):
        assert listenbrainz_history._ask_delay(asked) <= listenbrainz_history.EXPORT_ASK_CAP * 1.15


def test_a_removal_derives_again_only_the_cards_of_the_sittings_it_touched(node):
    """The cards are kept for the newest month; a removal re-derives the
    sittings its listens were in, and no card appears for a sitting that had
    none (an older one, beyond the month)."""
    from playback.sessions import rebuild_imported_sessions
    from psycopg2.extras import RealDictCursor
    track = _own_listen(node, T0 - timedelta(days=200))
    with node.cursor() as cur:
        for at, source in ((T0 - timedelta(days=60), "lastfm"), (T0, "lastfm"),
                           (T0 + timedelta(minutes=4), "listenbrainz"),
                           (T0 + timedelta(minutes=8), "lastfm"),
                           (T0 + timedelta(hours=5), "lastfm")):
            cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at,
                                                          duration_listened, completed, source)
                           VALUES (%s, %s, %s, 200, TRUE, %s)""",
                        (track, at, at + timedelta(minutes=3), source))
    with node.cursor(cursor_factory=RealDictCursor) as dcur:
        rebuild_imported_sessions(dcur)

    def cards():
        with node.cursor() as cur:
            cur.execute("SELECT id::text, started_at, track_count FROM listening_sessions "
                        "WHERE source <> 'sautium' ORDER BY started_at")
            return cur.fetchall()
    before = cards()
    assert [(c[1], c[2]) for c in before] == [(T0, 3), (T0 + timedelta(hours=5), 1)]

    listenbrainz_history.remove_imported()

    after = cards()
    assert [(c[1], c[2]) for c in after] == [(T0, 2), (T0 + timedelta(hours=5), 1)]
    assert after[1] == before[1]


def test_the_walk_waits_listenbrainzs_reset_in_and_reads_on(node, fake):
    with node.cursor() as cur:
        cur.execute("INSERT INTO listenbrainz_import (username, watermark_at) VALUES (%s, %s)",
                    (NAME.lower(), T0 - timedelta(days=1)))
    fake.history = [_lb(0)]
    path = f"/1/user/{NAME}/listens"
    fake.answers[("GET", path)].append((429, {"X-RateLimit-Reset-In": "0.2"}, {"code": 429}))

    listenbrainz_history._run(NAME.lower(), "sync")

    assert [w[0] for w in _waiting(node)] == [T0]
    assert _import_row(node)[0] > T0 - timedelta(days=1) and _import_row(node)[4] is None


def test_an_export_whose_lines_give_no_listen_moves_no_watermark(node, fake):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("listens/2026/12.jsonl", '{"listened_at": "2026-12-05T10:00:00Z"}\n')
    fake.archive = buf.getvalue()
    fake.history = [_lb(0)]        # what ListenBrainz holds, and the export did not give

    listenbrainz_history._run(NAME.lower(), "connected")

    row = _import_row(node)
    assert row[0] is None and row[1] is None and "could not be read" in row[4]


def test_a_start_removes_what_a_killed_process_left_of_a_download(node):
    listenbrainz_history.EXPORT_DIR.mkdir(parents=True)
    (listenbrainz_history.EXPORT_DIR / "7.part").write_bytes(b"listens")
    listenbrainz_history.resume()
    assert list(listenbrainz_history.EXPORT_DIR.iterdir()) == []


# ---------------------------------------------------------------------------
# The outbox
# ---------------------------------------------------------------------------

def _played(conn, minutes=0, title="Kiss of Life"):
    """A track this node plays: its file's recording, its copy's release, its
    one artist's MBID."""
    track, album, artist = (str(uuid.uuid4()) for _ in range(3))
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Love Deluxe')", (album,))
        cur.execute("INSERT INTO album_variants (album_id, directory_path, release_mbid) "
                    "VALUES (%s, %s, %s) RETURNING id", (album, f"/m/{album}", RELEASE))
        variant = cur.fetchone()[0]
        cur.execute("""INSERT INTO media_files (track_id, album_variant_id, file_path, recording_mbid)
                       VALUES (%s, %s, %s, %s) RETURNING id""", (track, variant, f"/m/{track}.flac", REC))
        media_file = cur.fetchone()[0]
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Sade') ON CONFLICT (name) DO NOTHING",
                    (artist,))
        cur.execute("SELECT id FROM artists WHERE name = 'Sade'")
        artist = cur.fetchone()[0]
        cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (track, artist))
        cur.execute("""INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')
                       ON CONFLICT DO NOTHING""", (ARTIST_MBID, artist))
    return dict(track_id=track, media_file_id=media_file,
                started_at=T0 + timedelta(minutes=minutes, seconds=0.6),
                artist="Sade", title=title, album="Love Deluxe", duration=298.4)


def _outbox(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM listenbrainz_outbox")
        return cur.fetchone()[0]


def test_a_listen_is_queued_only_while_the_switch_is_on_and_goes_out_with_what_names_it(node, fake):
    listen = _played(node)
    listenbrainz_submit.queue(**listen)
    assert _outbox(node) == 0

    listenbrainz_auth.set_submit(True)
    listenbrainz_submit.queue(**listen)
    listenbrainz_submit.drain()

    assert _outbox(node) == 0
    [(kind, [sent])] = fake.submitted
    assert kind == "single" and sent["listened_at"] == int(listen["started_at"].timestamp())
    meta = sent["track_metadata"]
    assert (meta["artist_name"], meta["track_name"], meta["release_name"]) == ("Sade", "Kiss of Life",
                                                                              "Love Deluxe")
    assert meta["additional_info"] == {"media_player": "Sautium", "media_player_version": "9.9.9",
                                       "submission_client": "Sautium", "submission_client_version": "9.9.9",
                                       "recording_mbid": REC, "release_mbid": RELEASE,
                                       "artist_mbids": [ARTIST_MBID], "duration_ms": 298400}


@pytest.mark.parametrize("confidence", ["phantom", "ai"])
def test_a_listen_names_no_artist_mbid_a_guess_or_the_ai_canon_bound(node, fake, confidence):
    """B-433: a listen is a public record under the person's name: an
    artist's MBID only as a tier bound it on evidence — a phantom's is a
    guess by name, the AI canon's a judgment that never leaves the node.
    ListenBrainz maps the artist's name on its own side."""
    listen = _played(node)
    with node.cursor() as cur:
        cur.execute("UPDATE artist_mbids SET confidence = %s WHERE mbid = %s", (confidence, ARTIST_MBID))
    listenbrainz_auth.set_submit(True)
    listenbrainz_submit.queue(**listen)
    listenbrainz_submit.drain()

    [(_kind, [sent])] = fake.submitted
    info = sent["track_metadata"]["additional_info"]
    assert "artist_mbids" not in info
    assert (info["recording_mbid"], info["release_mbid"]) == (REC, RELEASE)


def test_a_backlog_goes_out_as_one_import(node, fake):
    listenbrainz_auth.set_submit(True)
    for m in (0, 5, 10):
        listenbrainz_submit.queue(**_played(node, m, title=f"Song {m}"))
    listenbrainz_submit.drain()
    assert [(k, len(p)) for k, p in fake.submitted] == [("import", 3)] and _outbox(node) == 0


def test_a_429_waits_listenbrainzs_own_reset_then_sends(node, fake):
    listenbrainz_auth.set_submit(True)
    fake.answers[("POST", "/1/submit-listens")].append(
        (429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-In": "0.3"}, {"code": 429, "error": "slow"}))
    listenbrainz_submit.queue(**_played(node))
    listenbrainz_submit.drain()
    assert len(fake.submitted) == 1 and _outbox(node) == 0


def test_a_401_keeps_the_listens_for_the_next_token(node, fake):
    listenbrainz_auth.set_submit(True)
    fake.answers[("POST", "/1/submit-listens")].append((401, {}, {"code": 401, "error": "Invalid token"}))
    listenbrainz_submit.queue(**_played(node))
    listenbrainz_submit.drain()
    assert _outbox(node) == 1 and listenbrainz_auth.status()["refused"]
    assert not listenbrainz_auth.submitting()

    listenbrainz_auth.connect(OTHER_TOKEN, NAME, submit=True)       # the same account, a new token
    listenbrainz_submit.drain()
    assert _outbox(node) == 0 and len(fake.submitted) == 1


def test_a_server_error_keeps_the_listens_for_the_next_event(node, fake):
    listenbrainz_auth.set_submit(True)
    fake.answers[("POST", "/1/submit-listens")].append((503, {}, {"code": 503, "error": "down"}))
    listenbrainz_submit.queue(**_played(node))
    listenbrainz_submit.drain()
    assert _outbox(node) == 1 and fake.submitted == []
    listenbrainz_submit.drain()
    assert _outbox(node) == 0 and len(fake.submitted) == 1


def test_a_listen_listenbrainz_refuses_is_dropped_and_the_rest_sent(node, fake):
    listenbrainz_auth.set_submit(True)
    fake.refuse_titles = {"Bad"}
    for m, title in ((0, "Good"), (5, "Bad"), (10, "Also good")):
        listenbrainz_submit.queue(**_played(node, m, title=title))
    listenbrainz_submit.drain()
    assert _outbox(node) == 0
    assert sorted(p[0]["track_metadata"]["track_name"] for _, p in fake.submitted) == ["Also good", "Good"]


def test_disconnect_midway_through_a_refused_batch_sends_nothing_more(node, fake, monkeypatch):
    """A batch ListenBrainz refused goes out a listen at a time; a Disconnect
    meanwhile ends it — no listen goes out with the token disconnected."""
    listenbrainz_auth.set_submit(True)
    for m in range(4):
        assert listenbrainz_submit.queue(**_played(node, minutes=m, title=f"Song {m}"))
    fake.refuse_titles = {"Song 0"}
    sent = []
    real = listenbrainz_api.submit

    def submit(token, kind, payload):
        if kind == "import" and len(payload) == 1:
            sent.append(payload[0]["track_metadata"]["track_name"])
            if len(sent) == 2:
                listenbrainz_auth.disconnect()
        return real(token, kind, payload)
    monkeypatch.setattr(listenbrainz_api, "submit", submit)

    listenbrainz_submit.drain()

    assert sent == ["Song 0", "Song 1"]
    assert [p[0]["track_metadata"]["track_name"] for _, p in fake.submitted] == ["Song 1"]


def test_a_401_to_a_token_since_replaced_is_no_verdict_on_the_new_one(node):
    _, gen = listenbrainz_auth.credentials()
    listenbrainz_auth.connect(OTHER_TOKEN, NAME, submit=True)
    listenbrainz_auth.token_refused(gen)
    assert listenbrainz_auth.refused() is False and listenbrainz_auth.submitting() is True
    _, gen = listenbrainz_auth.credentials()
    listenbrainz_auth.token_refused(gen)
    assert listenbrainz_auth.refused() is True


def test_a_session_whose_account_changed_writes_nothing(node, fake, monkeypatch):
    """A Sync that raced a Disconnect and a Connect began with the old
    account's token: it writes nothing and asks nothing more with it."""
    fake.archive = _archive([_lb(0)])
    real = listenbrainz_api.create_export
    at = {}

    def create_then_reconnect(token, end_time):
        answer = real(token, end_time)
        # The same account, a new token: its import row stays
        listenbrainz_auth.connect(OTHER_TOKEN, NAME, submit=False)
        at["calls"] = len(fake.calls)
        return answer
    monkeypatch.setattr(listenbrainz_api, "create_export", create_then_reconnect)

    listenbrainz_history._run(NAME.lower(), "sync")

    assert _waiting(node) == [] and fake.calls[at["calls"]:] == []
    assert _import_row(node)[1] is None          # nothing of the export written


def test_a_listen_queued_as_the_account_goes_is_not_kept_for_the_next(node, scratch_dsn):
    """A disconnect under way (its token and outbox deleted, not committed):
    a listen queued meanwhile waits for it and is not queued — read without
    the lock, its gate would see the token still there and the listen would
    outlive the disconnect."""
    listenbrainz_auth.set_submit(True)
    listen = _played(node)
    other = psycopg2.connect(scratch_dsn)
    try:
        with other.cursor() as cur:
            cur.execute("DELETE FROM user_settings WHERE key = 'listenbrainz.token'")
            cur.execute("DELETE FROM listenbrainz_outbox")
        queued = []
        t = threading.Thread(target=lambda: queued.append(listenbrainz_submit.queue(**listen)))
        t.start()
        deadline = datetime.now() + timedelta(seconds=10)
        with node.cursor() as cur:
            while t.is_alive() and datetime.now() < deadline:
                cur.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                            "AND query LIKE '%%listenbrainz_outbox%%'")
                if cur.fetchone()[0]:
                    break
        other.commit()
        t.join(10)
    finally:
        other.close()
    assert queued == [False] and _outbox(node) == 0


def _rewrite(scratch_dsn, old, new):
    """The canon's rewrite of a track's uuid, committed (canon.identity)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from canon.identity import _update_track_uuid
    engine = create_engine(scratch_dsn)
    with Session(engine) as db:
        _update_track_uuid(db, old, new)
        db.commit()
    engine.dispose()


@pytest.mark.parametrize("how", ["renamed", "merged", "its file moved"])
def test_a_listen_whose_track_the_canon_rewrote_goes_out_with_its_mbids(node, fake, scratch_dsn, how):
    """B-276: a listen names the track it is of NOW — its file's, else where
    the canon took its uuid (play_stats.listen_track_sql), as its history
    row does. A streamed slot keeps the uuid it was queued with (its outputs
    know its stream by it) while the canon renames that track, or merges it
    into the track this node binds to the recording; a file slot keeps the
    uuid of the track its file was on until the canon's word comes, the file
    moved meanwhile to the bound one. Read by the slot's uuid, the
    submission went without the recording and the artist."""
    listen = _played(node)
    bound, media_file = listen["track_id"], listen["media_file_id"]
    other = str(uuid.uuid4())
    with node.cursor() as cur:
        # the recording is the track's binding, not the file's own word
        cur.execute("UPDATE media_files SET recording_mbid = NULL WHERE id = %s", (media_file,))
        cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, confidence) "
                    "VALUES (%s, %s, 'name_exact')", (REC, bound))
        if how != "renamed":
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Kiss of Life')", (other,))
    if how == "renamed":
        heard, played = bound, None
        _rewrite(scratch_dsn, bound, other)
    elif how == "merged":
        heard, played = other, None
        _rewrite(scratch_dsn, other, bound)
    else:
        heard, played = other, media_file
    listenbrainz_auth.set_submit(True)
    assert listenbrainz_submit.queue(**dict(listen, track_id=heard, media_file_id=played))
    listenbrainz_submit.drain()
    [(_kind, [sent])] = fake.submitted
    info = sent["track_metadata"]["additional_info"]
    assert (info.get("recording_mbid"), info.get("artist_mbids")) == (REC, [ARTIST_MBID])


def test_another_account_starts_afresh(node, fake):
    listenbrainz_auth.set_submit(True)
    listenbrainz_submit.queue(**_played(node))
    fake.users[OTHER_TOKEN] = "Someone Else"
    listenbrainz_auth.connect(OTHER_TOKEN, "Someone Else", submit=True)
    assert _outbox(node) == 0


def test_a_submitted_listen_read_back_from_the_history_is_the_same_listen(node, fake):
    """The same_listen round trip: what Sautium submitted comes back in the
    history at whole seconds, and never enters the waiting room."""
    listenbrainz_auth.set_submit(True)
    listen = _played(node)
    with node.cursor() as cur:
        cur.execute("""INSERT INTO listening_history (track_id, media_file_id, started_at, ended_at,
                                                      duration_listened, completed, skipped)
                       VALUES (%s, %s, %s, %s, 298, TRUE, FALSE)""",
                    (listen["track_id"], listen["media_file_id"], listen["started_at"],
                     listen["started_at"] + timedelta(seconds=298)))
    listenbrainz_submit.queue(**listen)
    listenbrainz_submit.drain()
    fake.history = [{**p, "recording_msid": str(uuid.uuid4())} for _, ps in fake.submitted for p in ps]
    with node.cursor() as cur:
        cur.execute("INSERT INTO listenbrainz_import (username, watermark_at) VALUES (%s, %s)",
                    (NAME.lower(), T0 - timedelta(days=1)))

    listenbrainz_history._run(NAME.lower(), "sync")

    assert _waiting(node) == [] and len(_asked(fake, "GET", "/1/user/")) == 1


def test_now_playing_goes_out_only_while_submitting(node, fake):
    listenbrainz_submit.playing_now(artist="Sade", title="Kiss of Life", album=None, duration=None)
    listenbrainz_auth.set_submit(True)
    listenbrainz_submit.playing_now(artist="Sade", title="Kiss of Life", album=None, duration=330.0)
    for t in threading.enumerate():
        if t.name == "listenbrainz-now":
            t.join(5)
    [(kind, [sent])] = fake.submitted
    assert kind == "playing_now" and "listened_at" not in sent
    assert sent["track_metadata"]["additional_info"]["duration_ms"] == 330000


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

def test_the_status_a_page_reads_carries_no_token(node):
    state = {**listenbrainz_auth.status(), "history": listenbrainz_history.status()}
    assert state["user"] == NAME and state["connected"]
    assert TOKEN not in json.dumps(state, default=str)


def test_no_support_bundle_carries_a_token_or_a_session_key(node, scratch_dsn):
    from desktop import diag_bundle
    with node.cursor() as cur:
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('lastfm.session_key', '"sk-lbu1"')
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    conn = psycopg2.connect(scratch_dsn)
    try:
        said = json.dumps(diag_bundle.settings_allowlisted(conn), default=str)
    finally:
        conn.close()
    assert TOKEN not in said and "sk-lbu1" not in said
    assert not any("listenbrainz" in r or "lastfm" in r for r in diag_bundle.BACKEND_READS)


def test_a_collected_log_line_carries_no_listenbrainz_token():
    """PostgreSQL logs a failed statement's text, the setting row's value in
    it; a request's headers are ListenBrainz's Token scheme."""
    from desktop.p2p.diag_protocol import scrub_secrets
    for line in (f"STATEMENT:  INSERT INTO user_settings (key, value) VALUES "
                 f"('listenbrainz.token', '\"{TOKEN}\"'::jsonb)",
                 f"Authorization: Token {TOKEN}",
                 f"{{'authorization': 'Token {TOKEN}'}}",
                 f'{{\\"authorization\\": \\"Token {TOKEN}\\"}}',
                 f'DETAIL:  Failing row contains (listenbrainz.token, "{TOKEN}", 2026-12-05).',
                 f"{{'token': '{TOKEN}'}}"):
        assert TOKEN not in scrub_secrets(line), line
