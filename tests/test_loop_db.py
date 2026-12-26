"""No request reads the database on the event loop (LOOP-DB-1).

The Web UI, the peer surface and every stream of both are one event loop of
the backend's process. A read of the database made on it holds them all for as
long as the read takes: a list of chats that waited for a table's lock held
/health, the player and every other page with it. So what ends in the database
runs on a thread — a route with nothing to await is a plain `def` (FastAPI's
pool runs it), one that awaits hands its piece of work over whole
(asyncio.to_thread, a lane of db_pool). The DLNA output has a loop of its own,
under the same rule: a load's read held the pause, the volume and the position
with it (B-642).

The first tests read the code: from every `async def`, and every function
handed to the loop to call, through the plain calls it makes, to a call that
is the database's. What they cannot see: a function reached through a value —
a callable a class was given, a method whose name two classes share. The last
runs the node's own app over a table another session holds locked.
"""

import ast
import functools
import sys
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
for path in (REPO, BACKEND):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


# -- the code, read ------------------------------------------------------------

# What runs on another loop than the backend's: a file, a class or a function,
# and which loop that is. A read there holds that loop's own work
OTHER_LOOPS = {
    ("desktop/p2p/sync_server.py", ""): "the launcher's process: its peer surface",
    ("desktop/p2p/p2p_manager.py", ""): "the launcher's process: its P2P manager",
    ("desktop/p2p/identity_registry.py", "_selftest"): "a command by hand",
    ("backend/routers/player.py", "_look_kept"): "the output scan's own (asyncio.run on its thread)",
    ("backend/routers/player.py", "_scan_look"): "the output scan's own (asyncio.run on its thread)",
}

# What reads the database once, before the node serves, and answers from
# memory after: a call from the loop ends here
FROM_MEMORY = {
    ("backend/device_auth.py", "_epoch"): "read at the start (device_auth.prime)",
    ("backend/hardware_profile.py", "resolve"): "decided at the start; an attach of the models decides it "
                                                "again on its own thread (resolve_again)",
}

# The start itself may wait for the database up to here: nothing is served
# before the peer surface's port opens, and its own port opens at the end
SERVED_FROM = "_serve_p2p"

# A call that is the database's, by its name
_DB_METHODS = {"execute", "executemany", "commit", "rollback", "fetchone", "fetchmany", "fetchall", "getconn", "putconn",
               "cursor", "scalars"}
_DB_NAMES = {"SessionLocal", "get_db_context", "get_conn", "execute_values"}
_DB_DOTTED = {"psycopg2.connect", "psycopg.connect"}
# What the loop is asked to call by itself
_LOOP_CALLS = {"call_soon", "call_soon_threadsafe", "call_later", "call_at", "add_done_callback", "add_reader",
               "add_signal_handler"}
# Method names of the language's own types: `x.get()` names no function here
_COMMON = {n for t in (dict, list, set, str, bytes) for n in dir(t)} | {
    "acquire", "body", "cancel", "close", "connect", "critical", "debug", "done", "error", "exception", "info", "is_set",
    "json", "log", "open", "put", "read", "release", "result", "run", "send", "set", "start", "stop", "stream", "text",
    "wait", "warning", "write"}


class _Function:
    def __init__(self, path, name, node, cls, parent):
        self.path, self.name, self.node, self.cls, self.parent = path, name, node, cls, parent
        self.at = (path, name)
        self.inner: dict = {}
        self.calls: list = []            # (function called, line)
        self.database: list = []         # lines
        self.is_async = isinstance(node, ast.AsyncFunctionDef)


def _own(node):
    """The nodes a function runs itself, not those of one defined in it."""
    todo = list(node.body)
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield n
        todo += ast.iter_child_nodes(n)


class Code:
    """The functions of `sources` ({path: text}) and what each calls."""

    def __init__(self, sources: dict):
        self.functions: list = []
        self.modules: dict = {}                      # dotted name → path
        self.top = defaultdict(dict)                 # path → {name: function}
        self.classes = defaultdict(dict)             # path → {class: {method: function}}
        self.bases: dict = {}
        self.names = defaultdict(dict)               # path → {name: (path, None or a symbol)}
        self.methods = defaultdict(list)             # method name → functions
        self.on_loop: list = []                      # handed to the loop to call
        trees = {path: ast.parse(text) for path, text in sources.items()}
        for path in trees:
            dotted = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
            self.modules[dotted] = path
            self.modules.setdefault(dotted.removeprefix("backend."), path)
        for path, tree in trees.items():
            self._imports(path, tree)
            self._define(path, tree, [], None, None)
        for f in self.functions:
            self._read(f)

    def _imports(self, path, tree):
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    name = a.asname or a.name.split(".")[0]
                    module = self.modules.get(a.name if a.asname else name)
                    if module:
                        self.names[path][name] = (module, None)
            elif isinstance(n, ast.ImportFrom):
                package = n.module or ""
                if n.level:
                    package = ".".join([*path.removesuffix(".py").split("/")[:-n.level], *filter(None, [n.module])])
                for a in n.names:
                    module = self.modules.get(f"{package}.{a.name}")
                    if module:
                        self.names[path][a.asname or a.name] = (module, None)
                    elif package in self.modules:
                        self.names[path][a.asname or a.name] = (self.modules[package], a.name)

    def _define(self, path, node, scope, cls, parent):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                f = _Function(path, ".".join([*scope, child.name]), child, cls, parent)
                self.functions.append(f)
                if isinstance(node, ast.ClassDef):
                    self.classes[path][cls][child.name] = f
                    self.methods[child.name].append(f)
                elif parent is not None:
                    parent.inner[child.name] = f
                else:
                    self.top[path][child.name] = f
                self._define(path, child, [*scope, child.name], cls, f)
            elif isinstance(child, ast.ClassDef):
                self.classes[path].setdefault(child.name, {})
                self.bases[path, child.name] = [ast.unparse(b).rsplit(".", 1)[-1] for b in child.bases]
                self._define(path, child, [*scope, child.name], child.name, parent)
            elif not isinstance(child, ast.Lambda):
                self._define(path, child, scope, cls, parent)

    def _symbol(self, path, name):
        for _ in range(6):                           # re-exported through so many modules at most
            if name in self.top[path]:
                return self.top[path][name]
            if name in self.classes[path]:
                return self.classes[path][name].get("__init__")
            path, name = self.names[path].get(name, (None, None))
            if name is None:
                return None
        return None

    def _method(self, path, cls, name, depth=0):
        if depth > 6 or cls not in self.classes[path]:
            return None
        if name in self.classes[path][cls]:
            return self.classes[path][cls][name]
        for base in self.bases[path, cls]:
            where = path if base in self.classes[path] else self.names[path].get(base, (None, None))[0]
            found = where and self._method(where, base, name, depth + 1)
            if found:
                return found
        return None

    def _called(self, f, func):
        """The function `func`, an expression in `f`, names, or None."""
        if isinstance(func, ast.Name):
            scope = f
            while scope is not None:
                if func.id in scope.inner:
                    return scope.inner[func.id]
                scope = scope.parent
            return self._symbol(f.path, func.id)
        if not isinstance(func, ast.Attribute):
            return None
        symbol = None
        if isinstance(func.value, ast.Name):
            if func.value.id in ("self", "cls") and f.cls:
                return self._method(f.path, f.cls, func.attr)      # none: a value the class was given
            module, symbol = self.names[f.path].get(func.value.id, (None, None))
            if module and symbol is None:
                return self._symbol(module, func.attr)
        module = self.modules.get(ast.unparse(func.value))
        if module and symbol is None:                # else an object a module of its name holds
            return self._symbol(module, func.attr)
        known = self.methods.get(func.attr, ())
        return known[0] if len(known) == 1 and func.attr not in _COMMON else None

    def _read(self, f):
        for n in _own(f.node):
            if not isinstance(n, ast.Call):
                continue
            dotted = ast.unparse(n.func)
            last = dotted.rsplit(".", 1)[-1]
            if last in _LOOP_CALLS:
                for given in n.args:
                    handed = ([given] if isinstance(given, (ast.Name, ast.Attribute)) else
                              [c.func for c in ast.walk(given.body) if isinstance(c, ast.Call)]
                              if isinstance(given, ast.Lambda) else [])
                    self.on_loop += filter(None, (self._called(f, g) for g in handed))
            if (last in _DB_NAMES or dotted in _DB_DOTTED
                    or last in _DB_METHODS and isinstance(n.func, ast.Attribute)):
                f.database.append(n.lineno)
            called = self._called(f, n.func)
            if called is not None:
                f.calls.append((called, n.lineno))

    def ways(self, from_memory=()) -> dict:
        """{function: the way from it to the database}, by plain calls"""
        way = {}
        todo = deque()
        for f in self.functions:
            if f.database and f.at not in from_memory:
                way[f.at] = [f"{f.path}:{min(f.database)}"]
                todo.append(f)
        callers = defaultdict(list)
        for f in self.functions:
            for called, line in f.calls:
                callers[called.at].append((f, line))
        while todo:
            called = todo.popleft()
            if called.is_async:                      # its caller awaits it: it answers for itself
                continue
            for f, line in callers[called.at]:
                if f.at not in way and f.at not in from_memory:
                    way[f.at] = [f"{f.path}:{line} {called.name}", *way[called.at]]
                    todo.append(f)
        return way

    def to_the_database(self, from_memory=()) -> dict:
        """{what runs on a loop: {line: the way from there to the database}}"""
        way = self.ways(from_memory)
        found = defaultdict(dict)
        for f in {f.at: f for f in (*(f for f in self.functions if f.is_async), *self.on_loop)}.values():
            for line in f.database:
                found[f.at][line] = "the database itself"
            for called, line in f.calls:
                if called.at in way and not called.is_async:
                    found[f.at][line] = " -> ".join([called.name, *way[called.at]])
        return dict(found)


@functools.lru_cache(maxsize=1)
def _node() -> Code:
    return Code({path.relative_to(REPO).as_posix(): path.read_text(encoding="utf-8")
                 for top in ("backend", "desktop") for path in sorted((REPO / top).rglob("*.py"))})


def _reads_on_the_loop() -> dict:
    """{(file, function): {line: the way to the database}} on the backend's
    loop, once the node serves, and on the DLNA output's own."""
    code = _node()
    found = code.to_the_database(FROM_MEMORY)
    for path, name in list(found):
        if any(path == where and (not what or name == what or name.startswith(what + "."))
               for where, what in OTHER_LOOPS):
            del found[path, name]
    start = ("backend/main.py", "lifespan")
    [opens] = [n.lineno for f in code.functions if f.at == start for n in _own(f.node)
               if isinstance(n, ast.Call) and ast.unparse(n.func) == SERVED_FROM]
    late = {line: way for line, way in found.pop(start, {}).items() if line > opens}
    return {**found, **({start: late} if late else {})}


def test_nothing_on_the_backends_loops_reads_the_database():
    assert _reads_on_the_loop() == {}, (
        "a route with nothing to await is a plain def; one that awaits hands its piece of work to a thread "
        "whole (asyncio.to_thread, a lane of db_pool)")


def test_what_the_rule_leaves_out_is_there():
    """A name moved, gone or mended is no exception kept for nothing."""
    code = _node()
    assert set(FROM_MEMORY) <= set(code.ways())
    found = code.to_the_database(FROM_MEMORY)
    for where, what in OTHER_LOOPS:
        assert any(path == where and (not what or name == what or name.startswith(what + "."))
                   for path, name in found), (where, what)


def test_the_rule_sees_a_read_wherever_it_is_made():
    pool = "def get_conn(): ...\ndef db_query(sql):\n    with get_conn() as conn:\n        return conn.fetchall()\n"
    store = ("import db_pool\n"
             "class Store:\n"
             "    def kept(self):\n        return self._rows()\n"
             "    def _rows(self):\n        return db_pool.db_query('SELECT 1')\n"
             "store = Store()\n")
    route = """
import asyncio, db_pool
from store import store
def helper(): return store.kept()
async def directly(): return db_pool.db_query("SELECT 1")
async def through_a_service(): return helper()
async def in_a_stream():
    while True:
        yield store.kept()
async def awaited(): return await through_a_service()
async def handed(): return await asyncio.to_thread(helper)
async def handed_whole():
    def work(): return helper()
    return await asyncio.to_thread(work)
async def called_inside():
    def work(): return helper()
    return work()
def plain(): return helper()
def told(): store.kept()
def from_a_thread(loop): loop.call_soon_threadsafe(told)
"""
    found = Code({"backend/db_pool.py": pool, "backend/store.py": store, "backend/routers/r.py": route}).to_the_database()
    assert sorted(name for _, name in found) == ["called_inside", "directly", "in_a_stream", "through_a_service", "told"]


# -- the node's app over a locked table ----------------------------------------

@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """The backend's own app, served over HTTP without its lifespan, on a
    database of its own: `ask(path)`, signed with the host's key."""
    pytest.importorskip("torch")
    httpx = pytest.importorskip("httpx")
    import uvicorn

    import auth_hmac
    import db_pool
    from config import settings
    from test_request_signing import signed
    url = urlsplit(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.chdir(BACKEND)              # main mounts static/ relative to its directory
    import main
    db_pool.close_pool()
    up = threading.Event()

    class Served(uvicorn.Server):
        async def startup(self, sockets=None):
            main.room_to_wait()         # as its lifespan does
            await super().startup(sockets=sockets)
            up.set()

    server = Served(uvicorn.Config(main.app, host="127.0.0.1", port=0, lifespan="off", log_config=None))
    thread = threading.Thread(target=server.run, name="the-node")
    thread.start()
    assert up.wait(30)
    base = "http://127.0.0.1:%d" % server.servers[0].sockets[0].getsockname()[1]
    key = auth_hmac.ensure_secret(main._API_SECRET_PATH)
    yield lambda path, within=30.0: httpx.get(base + path, headers=signed("GET", path, key=key), timeout=within)
    server.should_exit = True
    thread.join(30)
    db_pool.close_pool()


def test_the_node_answers_while_the_chats_list_waits_for_the_database(node, scratch_dsn):
    """A browser's six connections all wait for the list of chats, whose table
    another session holds: the health check and the player answer, and the
    lists come with the lock's end."""
    import psycopg2
    others = ("/health", "/api/player/status")
    for path in ("/api/chat/sessions", *others):          # the first of each imports what it needs
        assert node(path, 120.0).status_code == 200
    holder, looker = psycopg2.connect(scratch_dsn), psycopg2.connect(scratch_dsn)
    looker.autocommit = True
    try:
        with holder.cursor() as cur, looker.cursor() as look, ThreadPoolExecutor(6) as browser:
            cur.execute("LOCK TABLE chat_sessions IN ACCESS EXCLUSIVE MODE")
            lists = [browser.submit(node, "/api/chat/sessions", 120.0) for _ in range(6)]
            try:
                waiting, until = 0, time.monotonic() + 30
                while waiting < 6 and time.monotonic() < until:
                    look.execute("SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                                 (holder.info.backend_pid,))
                    waiting = look.fetchone()[0]
                answers = {path: node(path).status_code for path in others for _ in range(3)}
                assert answers == dict.fromkeys(others, 200)
                assert waiting == 6 and not any(one.done() for one in lists)
            finally:
                holder.rollback()
            assert [one.result().status_code for one in lists] == [200] * 6
    finally:
        holder.close()
        looker.close()


# -- what the loop had kept in order --------------------------------------------

def test_new_pressed_on_two_pages_at_once_opens_one_chat(node, monkeypatch):
    from routers import chat
    looked = chat._db_query_one

    def slowly(*asked):
        row = looked(*asked)
        time.sleep(0.05)
        return row
    monkeypatch.setattr(chat, "_db_query_one", slowly)
    with ThreadPoolExecutor(6) as pages:
        assert len({row["id"] for row in pages.map(lambda _: chat.create_session(), range(6))}) == 1


def test_new_never_hands_back_a_chat_whose_first_message_is_on_its_way(node, monkeypatch):
    from routers import chat
    empty, look = chat.create_session()["id"], chat._db_query_one
    assert chat.create_session()["id"] == empty

    def claimed_meanwhile(*asked):
        row = look(*asked)
        monkeypatch.setitem(chat._active_runs, empty, None)      # its message not written yet
        return row
    monkeypatch.setattr(chat, "_db_query_one", claimed_meanwhile)
    assert chat.create_session()["id"] != empty


def test_a_message_to_a_chat_deleted_meanwhile_finds_no_chat(node, monkeypatch):
    from fastapi import HTTPException

    from routers import chat
    session = chat.create_session()["id"]
    monkeypatch.setattr(chat, "_resolve_provider", lambda asked: "anthropic")
    monkeypatch.setattr(chat, "_resolve_model", lambda *asked: "")
    monkeypatch.setattr(chat, "signed_by", lambda request: chat.delete_session(session) and None)
    with pytest.raises(HTTPException) as refused:
        chat.send_message(session, chat.ChatMessageRequest(message="hello"), None)
    assert refused.value.status_code == 404 and session not in chat._active_runs
