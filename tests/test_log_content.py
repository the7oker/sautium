"""What a node's logs keep — and so what a support bundle's log excerpt or a
saved report can carry: no query string of a request (a search, a signed
media URL, a one-use token), no request URL httpx would name at INFO, no
title of a track played or skipped, no text of a message to the assistant, no
email address; a saved report scrubbed of addresses and paths; and on
Docker, a bounded log per container. And where logging is set: by a
process's entry point, never by an import.
"""

import ast
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

BACKEND = REPO_ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

# The backend's logging as every runtime applies it (config.LOGGING_CONFIG),
# in a process of its own: an access line as uvicorn writes it, and httpx's
# request line.
DRIVER = r"""
import logging, logging.config, sys
sys.path.insert(0, %(backend)r)
from config import LOGGING_CONFIG
logging.config.dictConfig(LOGGING_CONFIG)
logging.getLogger("uvicorn.access").info(
    '%%s - "%%s %%s HTTP/%%s" %%d', "192.0.2.5:51000", "GET",
    "/api/discovery/search?q=a+private+search&sig=abc123", "1.1", 200)
logging.getLogger("httpx").info(
    'HTTP Request: GET https://example.org/check-email?email=someone%%40example.com "HTTP/1.1 200 OK"')
logging.getLogger("httpx").warning("httpx warns: kept")
logging.getLogger("lyricsgenius.genius").info('Searching for "A Private Title" by A Private Artist...')
logging.getLogger("lyricsgenius.genius").warning("No results found for: 'A Private Title'")
logging.getLogger("urllib3.connectionpool").warning(
    "Retrying (%%r) after connection broken by '%%r': %%s", 2, "reset", "/search?q=A+Private+Title")
logging.getLogger("pylast").info("track.scrobble")
"""


def test_the_access_line_keeps_no_query_and_no_client_names_a_lookup():
    proc = subprocess.run([sys.executable, "-c", DRIVER % {"backend": str(BACKEND)}],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert '"GET /api/discovery/search HTTP/1.1" 200' in out
    assert "private" not in out and "abc123" not in out
    assert "someone" not in out and "httpx warns: kept" in out
    assert "Private" not in out and "track.scrobble" not in out


_LOGGING_SETUP = {"basicConfig", "dictConfig", "fileConfig"}


def _is_main_guard(test: ast.expr) -> bool:
    return (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
            and test.left.id == "__name__" and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == "__main__")


def _set_up_at_import(tree: ast.Module) -> list:
    """The lines of a module that configure logging as it is imported: a
    call outside every function and `__main__` block. A stack, not
    recursion: a long chain of `+` is as deep as it is long."""
    found, todo = [], [tree]
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.If) and _is_main_guard(node.test):
            todo.extend(node.orelse)
            continue
        if isinstance(node, ast.Call) and getattr(
                node.func, "attr", getattr(node.func, "id", None)) in _LOGGING_SETUP:
            found.append(node.lineno)
        todo.extend(ast.iter_child_nodes(node))
    return sorted(found)


def test_no_module_configures_logging_when_it_is_imported():
    """B-277: cli.py's dictConfig at its import took pytest's log capture
    from the first test that imported it, as any import that configures
    logging sets the handlers and levels of whatever process imported it.
    A process's entry point configures it: entrypoint.py and
    desktop.backend_serve for the backend, a script's `main` or `__main__`.
    What a library does in its own code is not ours: FastMCP's constructor,
    run as an MCP server's module is imported, calls basicConfig — a no-op
    wherever the root has a handler, and replaced by the server's `main`."""
    found = [f"{f.relative_to(REPO_ROOT).as_posix()}:{line}"
             for part in ("backend", "desktop", "mcp", "scripts", "tests")
             for f in sorted((REPO_ROOT / part).rglob("*.py"))
             for line in _set_up_at_import(ast.parse(f.read_text(encoding="utf-8")))]
    assert found == []


def test_a_listen_logs_no_title_at_info(monkeypatch, caplog):
    from playback import tracker
    from playback.queue import QueueItem
    monkeypatch.setattr(tracker, "_write_listen", lambda p: None)
    monkeypatch.setattr(tracker, "_scrobble_async", lambda method, **kw: True)
    monkeypatch.setattr(tracker, "_play_session", None)
    item = QueueItem(track_id="0f0e0d0c-0b0a-4908-8706-050403020100", media_file_id=None,
                     source={"kind": "proxy", "token": "t"}, title="A Private Title",
                     artist="A Private Artist", duration_seconds=200.0, preview=True,
                     provider="youtube", excerpt=False)
    with caplog.at_level(logging.INFO):
        for pos in (0.0, 150.0, 199.0):
            tracker.track_play_event("playing", pos, 200.0, item)
        tracker.track_play_event("stopped", 0.0, 0.0, None)
        assert tracker.written(10)
    assert not [r for r in caplog.records
                if r.levelno >= logging.INFO and "Private" in r.getMessage()]


@pytest.mark.parametrize("busy", [True, False])
def test_a_refused_reorder_logs_no_title_of_a_track_the_person_tapped(monkeypatch, caplog, busy):
    """A queue change the output refused carries what the person's words
    made meanwhile could not do — a track tapped, by its title — for the
    route to answer them: the answer names it, the log does not, nor does
    the error's traceback."""
    import traceback
    import types

    from fastapi import HTTPException
    from playback.hqp_link import Dropped
    from routers import player as player_router

    from contextlib import nullcontext

    from playback.manager import PlaybackManager

    output = types.SimpleNamespace(
        mutation=nullcontext,
        queue_start=lambda: "A Private Title, played meanwhile, is not in the queue — not played")
    raised = Dropped("a newer intent came first") if busy else RuntimeError("the database is away")
    try:
        with PlaybackManager()._output_mutation(lambda: output):
            raise raised
    except type(raised) as e:
        error = e

    def refuse(plan):
        raise error

    items = [types.SimpleNamespace(track_id=t) for t in ("t1", "t2", "t3")]
    monkeypatch.setattr(player_router, "manager", types.SimpleNamespace(
        queue=types.SimpleNamespace(snapshot=lambda: list(items)),
        latest_status={"track_index": 1, "state": "playing", "position": 0},
        active=None, held=None, apply_reorder=refuse))
    with caplog.at_level(logging.INFO), pytest.raises(HTTPException) as answered:
        player_router.reorder(player_router.ReorderRequest(order=["t1", "t3", "t2"]))
    assert answered.value.status_code == (409 if busy else 503)
    assert "A Private Title" in answered.value.detail
    assert caplog.records and not [r for r in caplog.records if "Private" in r.getMessage()
                                   or (r.exc_info and "Private" in "".join(
                                       traceback.format_exception(*r.exc_info)))]
    assert "Private" not in "".join(traceback.format_exception(error))


def _message_text_logged(path: Path) -> list:
    """Logger calls that format `message` itself — its length is allowed."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"):
            continue
        lengths = {id(arg) for call in ast.walk(node) if isinstance(call, ast.Call)
                   and isinstance(call.func, ast.Name) and call.func.id == "len"
                   for arg in call.args}
        for name in ast.walk(node):
            if isinstance(name, ast.Name) and name.id == "message" and id(name) not in lengths:
                found.append(f"{path.name}:{node.lineno}")
    return found


# What a node plays, searches for, and who its owner is: names these modules
# must not put in a line logged at INFO or above (their DEBUG lines may) — nor
# in the text of an exception they raise, which a caller logs or a playback
# trace keeps, nor in what they hand to a call that logs it, nor through a
# variable the function built from them. A path may appear in such a line —
# what ships is scrubbed, and a library file's name is cut to its extension
# (diag_protocol.scrub_personal) — but a bare file name may not: nothing
# marks it as one.
_CONTENT_ATTRS = {"title", "artist", "album", "username"}
_CONTENT_NAMES = {"search", "username", "artist", "title", "album", "artist_name", "track_name",
                  "album_name"}
_BARE_NAME_CALLS = {"basename"}
_LOGGED_LEVELS = {"info", "warning", "error", "exception", "critical"}
_LOGGING_CALLS = {"background", "lose_mirror"}      # each logs its first argument
_PLAY_MODULES = sorted([*BACKEND.glob("playback/**/*.py"), *BACKEND.glob("streaming/**/*.py"),
                        BACKEND / "routers" / "player.py", BACKEND / "lastfm_auth.py",
                        BACKEND / "auth_hmac.py", BACKEND / "genius.py", BACKEND / "lrclib.py"])


def _names_content(node: ast.AST, fmt: ast.AST = None, built: frozenset = frozenset()) -> bool:
    return any(isinstance(sub, ast.Attribute) and sub.attr in _CONTENT_ATTRS
               or isinstance(sub, ast.Name) and (sub.id in _CONTENT_NAMES or sub.id in built)
               or isinstance(sub, ast.Constant) and sub is not fmt and sub.value in _CONTENT_ATTRS
               or isinstance(sub, ast.Call) and getattr(sub.func, "attr", getattr(
                   sub.func, "id", None)) in _BARE_NAME_CALLS
               for sub in ast.walk(node))


def _carries_content(value: ast.AST) -> bool:
    """Whether an expression is content itself, or text built from it — not
    the result of a call that was handed some."""
    if isinstance(value, ast.JoinedStr):
        return _names_content(value)
    if isinstance(value, ast.BinOp):
        return _carries_content(value.left) or _carries_content(value.right)
    if isinstance(value, ast.BoolOp):
        return any(_carries_content(v) for v in value.values)
    if isinstance(value, ast.IfExp):
        return _carries_content(value.body) or _carries_content(value.orelse)
    if isinstance(value, ast.Call):
        name = getattr(value.func, "attr", getattr(value.func, "id", None))
        return name in _BARE_NAME_CALLS or name in ("format", "join") and _names_content(value)
    return isinstance(value, (ast.Attribute, ast.Name, ast.Subscript, ast.Dict, ast.List, ast.Tuple,
                              ast.Set, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
                      ) and _names_content(value)


def _built_from_content(fn: ast.AST) -> frozenset:
    """The variables a function assigns content: an f-string, a
    concatenation or a `.format` naming it, a title itself, a file's base
    name."""
    return frozenset(t.id for node in ast.walk(fn)
                     if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
                     and _carries_content(node.value)
                     for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
                     if isinstance(t, ast.Name))


def _content_logged(path: Path) -> list:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    built = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = _built_from_content(fn)
            for node in ast.walk(fn):
                built[id(node)] = built.get(id(node), frozenset()) | names
    found = []
    for node in ast.walk(tree):
        where = f"{path.relative_to(BACKEND)}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Raise) and node.exc is not None:
            if any(isinstance(s, ast.JoinedStr) and _names_content(s) for s in ast.walk(node.exc)):
                found.append(where)
            continue
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if (name in _LOGGED_LEVELS and isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name) and func.value.id == "logger"):
            fmt = node.args[0] if node.args else None
            if _names_content(node, fmt, built.get(id(node), frozenset())) or (
                    isinstance(fmt, ast.Constant)
                    and str(fmt.value).startswith("Host guard accepts")):
                found.append(where)
        elif name in _LOGGING_CALLS and node.args and _names_content(node.args[0]):
            found.append(where)
    return found


def test_no_logged_line_names_what_is_played_searched_or_who_listens():
    assert [hit for path in _PLAY_MODULES for hit in _content_logged(path)] == []


def test_a_played_files_path_leaves_the_node_without_its_name(tmp_path, monkeypatch, caplog):
    """What the local outputs log and raise about a library file — its
    transcode, a file gone since the scan, the URI HQPlayer is handed — names
    neither the file nor its folders once scrubbed for support, and a bare
    file name is not logged at INFO at all."""
    from desktop.p2p.diag_protocol import scrub_personal
    from hqplayer_client import file_path_to_uri, redact_uri
    from streaming import local
    from streaming.base import ProviderError

    folder = tmp_path / "Some Artist" / "Some Album"
    folder.mkdir(parents=True)
    played = folder / "05 Some Song Title.m4a"
    played.write_bytes(b"\0" * 64)

    class ffmpeg:
        """The transcode's child, as streaming.local runs it (killed on a cancel)."""

        def __init__(self, cmd, **kw):
            self.cmd, self.returncode = cmd, None

        def communicate(self, timeout=None):
            Path(self.cmd[-1]).write_bytes(b"fLaC" + b"\0" * 64)
            self.returncode = 0
            return None, b""

        def kill(self):
            pass

    monkeypatch.setattr(local.subprocess, "Popen", ffmpeg)
    provider = local.LocalTranscodeProvider()
    with caplog.at_level(logging.INFO):
        provider._download(str(played))
        with pytest.raises(ProviderError) as gone:
            provider._download(str(folder / "06 Another Title.m4a"))
    said = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    said += [str(gone.value), f"[Errno 2] No such file or directory: '{played}'",
             f"HQPlayer answered the add of {redact_uri(file_path_to_uri(str(played)))}: taken"]
    for line in said:
        shipped = scrub_personal(line)
        assert "Some" not in shipped and "Title" not in shipped, shipped


def test_no_agent_runner_logs_the_text_of_a_message():
    runners = [BACKEND / "claude_code_runner.py", BACKEND / "codex_runner.py"]
    assert [hit for path in runners for hit in _message_text_logged(path)] == []


def test_a_saved_report_names_no_address_or_path(tmp_path, monkeypatch):
    from desktop import diag_bundle
    monkeypatch.setattr(diag_bundle, "system_facts", lambda config, **kw: {})
    (tmp_path / "launcher.log").write_text(
        "INFO: peer 192.0.2.7:24001 answered for someone@example.com\n"
        "ERROR: [Errno 2] No such file or directory: '/home/someone/Music/x.flac'\n",
        encoding="utf-8")
    text = diag_bundle.save_report(data_dir=tmp_path, config={}, state="Failed",
                                   detail="").read_text(encoding="utf-8")
    assert "someone" not in text and "192.0.2" not in text
    assert "[private address]:24001" in text and "'…/[name].flac'" in text and "[email]" in text


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.mac.yml",
                                  "docker-compose.wsl.yml"])
def test_every_container_keeps_a_bounded_log(name):
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load((REPO_ROOT / name).read_text(encoding="utf-8"))["services"]
    assert services
    for service, spec in services.items():
        log = spec.get("logging") or {}
        assert log.get("driver") == "json-file", service
        assert log.get("options", {}).get("max-size") and log["options"].get("max-file"), service
