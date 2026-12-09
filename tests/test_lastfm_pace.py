"""One Last.fm pace per process (backend/lastfm.py).

Every request goes through `_PacedNetwork._delay_call`, which pylast calls
before each download once `limit_rate` is set. These tests guard the pylast
internals that hook relies on, the spacing under parallel callers, Last.fm's
own average (API terms 4.4), the single getInfo read of an artist, and the
cooldown reset on success. Pure logic — no network, no database, and no wall
time: the pace runs on a virtual clock its sleeps move.
"""

import ast
import inspect
import threading
from pathlib import Path
from xml.dom.minidom import parseString

import pylast
import pytest

import lastfm
from lastfm import LastFmService


def test_the_pylast_hooks_the_pace_relies_on_are_still_there():
    net = lastfm._PacedNetwork(api_key="k", api_secret="s")
    assert net.limit_rate is True
    src = inspect.getsource(pylast._Request._download_response)
    assert "limit_rate" in src and "_delay_call()" in src
    assert callable(getattr(pylast._BaseObject, "_request"))
    assert pylast.Artist("x", net).ws_prefix == "artist"


class _VirtualClock:
    """`lastfm.time` for a test: a sleep moves the clock instead of waiting."""

    def __init__(self):
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _SlotLog:
    """`lastfm._pace_lock` that notes every slot taken, read while still held
    — a stamp read after the lock lets go may already be a later caller's."""

    def __init__(self):
        self._lock = threading.Lock()
        self.slots = []

    def __enter__(self):
        self._lock.acquire()

    def __exit__(self, *exc):
        self.slots.append(lastfm._last_call)
        self._lock.release()


@pytest.fixture
def slots(monkeypatch):
    monkeypatch.setattr(lastfm, "time", _VirtualClock())
    monkeypatch.setattr(lastfm, "_last_call", 0.0)
    log = _SlotLog()
    monkeypatch.setattr(lastfm, "_pace_lock", log)
    return log.slots


def test_parallel_callers_never_share_a_slot(slots):
    nets = [lastfm._PacedNetwork(api_key="k", api_secret="s") for _ in range(6)]

    def call(net):
        for _ in range(2):
            net._delay_call()

    threads = [threading.Thread(target=call, args=(n,)) for n in nets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    gaps = [b - a for a, b in zip(slots, slots[1:])]
    assert len(slots) == 12
    assert min(gaps) >= lastfm._PACE_S - 1e-9


def test_no_five_minutes_average_two_requests_a_second(slots):
    """Last.fm's API terms, 4.4: "an average of two requests per second over
    any rolling five-minute period". Requests that answer at once are the
    worst case: the pace alone spaces them."""
    net = lastfm._PacedNetwork(api_key="k", api_secret="s")
    for _ in range(2_000):
        net._delay_call()
    window, most, first = 300.0, 0, 0
    for last, stamp in enumerate(slots):
        while stamp - slots[first] > window:
            first += 1
        most = max(most, last - first + 1)
    assert most / window <= 2.0, f"{most} requests in {window:.0f} s"


GET_INFO = """<?xml version="1.0" encoding="utf-8"?>
<lfm status="ok"><artist>
  <name>Sade</name>
  <mbid>2f9ecbed-27be-40e6-abca-6de49d50299e</mbid>
  <url>https://www.last.fm/music/Sade</url>
  <stats><listeners>2345678</listeners><playcount>98765432</playcount></stats>
  <similar><artist><name>Anita Baker</name><url>https://www.last.fm/music/Anita+Baker</url></artist></similar>
  <tags><tag><name>soul</name></tag></tags>
  <bio><published>01 Jan 2006</published>
    <summary><![CDATA[Sade is an English band.]]></summary>
    <content><![CDATA[Sade is an English band formed in London.]]></content></bio>
</artist></lfm>"""


def test_one_get_info_answer_carries_bio_stats_and_mbid():
    info = lastfm._artist_info(parseString(GET_INFO))
    assert info == {
        "bio": {"summary": "Sade is an English band.",
                "content": "Sade is an English band formed in London."},
        "stats": {"listeners": 2345678, "playcount": 98765432},
        "mbid": "2f9ecbed-27be-40e6-abca-6de49d50299e",
    }


def test_an_artist_without_mbid_or_bio_reads_as_none():
    doc = parseString('<lfm status="ok"><artist><name>X</name>'
                      '<stats><listeners>3</listeners><playcount>4</playcount></stats>'
                      '<bio><summary></summary></bio></artist></lfm>')
    info = lastfm._artist_info(doc)
    assert info["mbid"] is None and info["bio"] == {"summary": None, "content": None}


def test_a_successful_call_clears_the_cooldown(monkeypatch):
    cleared = []
    monkeypatch.setattr("api_cooldown.clear", lambda source: cleared.append(source))
    assert LastFmService._with_retry(lambda: 42, base_delay=0) == 42
    assert cleared == ["lastfm"]


class _Net:
    """pylast's exceptions read the network's name when stringified."""
    name = "Last.fm"


def test_a_verdict_does_not_clear_it(monkeypatch):
    cleared = []
    monkeypatch.setattr("api_cooldown.clear", lambda source: cleared.append(source))

    def not_found():
        raise pylast.WSError(_Net(), "6", "The artist you supplied could not be found")

    with pytest.raises(pylast.WSError):
        LastFmService._with_retry(not_found, base_delay=0)
    assert cleared == []


# --- One process on a node asks Last.fm: the backend -------------------------
#
# 4.4 counts the node's requests, and the pace is one per process: a second
# process asking Last.fm at its own pace would double the node's rate. So no
# entry point that starts a process of its own — a CLI command, a module's
# `__main__` block, the launcher, an MCP server — may reach the two names a
# Last.fm request is built from. Reached is read statically: a function reaches
# what its body names (nested functions and the imports inside it included),
# resolved through the module's and the function's own imports.

REPO = Path(__file__).resolve().parent.parent
_ASKERS = {"lastfm.LastFmService", "lastfm.lastfm_network"}
# The backend's own entries: its process is the one that asks.
_THE_BACKEND = {"backend/main.py", "backend/entrypoint.py", "desktop/backend_serve.py"}


def _module_name(rel: str) -> str:
    parts = rel[:-3].split("/")
    if parts[0] in ("backend", "mcp"):
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _node_modules() -> dict:
    out = {}
    for top in ("backend", "desktop", "mcp"):
        for f in sorted((REPO / top).rglob("*.py")):
            rel = f.relative_to(REPO).as_posix()
            if "/tests/" in rel or f.name.startswith("test_"):
                continue
            out[_module_name(rel)] = (rel, ast.parse(f.read_text(encoding="utf-8"), filename=rel))
    return out


def _imports(nodes, module: str, package: str) -> dict:
    """alias → dotted target ('lastfm.LastFmService', or a module's name)."""
    out = {}
    for n in nodes:
        if isinstance(n, ast.Import):
            for a in n.names:
                out[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(n, ast.ImportFrom):
            base = n.module or ""
            if n.level:
                up = package.split(".")[:len(package.split(".")) - (n.level - 1)]
                base = ".".join([p for p in up if p] + ([n.module] if n.module else []))
            for a in n.names:
                out[a.asname or a.name] = f"{base}.{a.name}" if base else a.name
    return out


def _call_graph():
    """{function: names it reaches}, and the entry points that are processes
    of their own. A function is 'module.qualname'; a module's `__main__`
    block is 'module.__main__'."""
    modules = _node_modules()
    defs, entries = {}, []

    for module, (rel, tree) in modules.items():
        package = module if rel.endswith("__init__.py") else module.rpartition(".")[0]
        top_imports = _imports(tree.body, module, package)
        local = {}
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local[n.name] = [(f"{module}.{n.name}", n)]
            elif isinstance(n, ast.ClassDef):
                local[n.name] = [(f"{module}.{n.name}", n)] + [
                    (f"{module}.{n.name}.{m.name}", m) for m in n.body
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        main_blocks = [n for n in tree.body if isinstance(n, ast.If)
                       and ast.unparse(n.test).replace("'", '"') == '__name__ == "__main__"']
        units = [u for us in local.values() for u in us]
        units += [(f"{module}.__main__", b) for b in main_blocks]
        for name, node in units:
            body = list(ast.walk(node))
            aliases = {**top_imports, **_imports(body, module, package)}
            reached = set()
            for n in body:
                if isinstance(n, ast.Name):
                    if n.id in local:
                        reached.add(f"{module}.{n.id}")
                    elif n.id in aliases:
                        reached.add(aliases[n.id])
                elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                    head = n.value.id
                    if head in aliases:
                        reached.add(f"{aliases[head]}.{n.attr}")
                    elif head in local:
                        reached.add(f"{module}.{head}.{n.attr}")
            defs[name] = reached
        if rel in _THE_BACKEND:
            continue
        if rel == "backend/cli.py" or rel.startswith(("desktop/", "mcp/")):
            entries += [u for u, _ in units if not u.endswith(".__main__")]
        entries += [u for u, _ in units if u.endswith(".__main__")]
    return defs, entries


def _reaches_an_asker(defs, entry):
    """The chain from `entry` to a Last.fm asker, or None."""
    seen, todo, path = {entry}, [entry], {entry: None}
    while todo:
        at = todo.pop()
        for nxt in defs.get(at, ()):
            if nxt in _ASKERS:
                chain, step = [nxt], at
                while step:
                    chain.append(step)
                    step = path[step]
                return " ← ".join(chain)
            if nxt in defs and nxt not in seen:
                seen.add(nxt)
                path[nxt] = at
                todo.append(nxt)
    return None


def test_only_the_backend_process_asks_lastfm():
    defs, entries = _call_graph()
    assert "cli.scan" in entries and "canon.scrobbles.__main__" in entries
    # The reading finds the backend's own askers, through a function-level
    # import and a thread's target alike, or it would pass by finding nothing.
    for asker in ("background_enrichment._step_missing_artists", "playback.tracker._scrobble_async",
                  "routers.artists._fetch_composer_bio", "lastfm_history.start",
                  "covers.resolve_cover_for_folder"):
        assert _reaches_an_asker(defs, asker), asker
    stray = [chain for chain in map(lambda e: _reaches_an_asker(defs, e), entries) if chain]
    assert stray == [], "a process of its own asks Last.fm:\n" + "\n".join(stray)
