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
    net = lastfm._PacedNetwork(lastfm.BACKGROUND, api_key="k", api_secret="s")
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
    monkeypatch.setattr(lastfm, "_count", lambda lane: None)   # the ledger: its own tests
    log = _SlotLog()
    monkeypatch.setattr(lastfm, "_pace_lock", log)
    return log.slots


def test_parallel_callers_never_share_a_slot(slots):
    lanes = (lastfm.PERSON, lastfm.HISTORY, lastfm.BACKGROUND)
    nets = [lastfm._PacedNetwork(lanes[n % 3], api_key="k", api_secret="s") for n in range(6)]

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
    net = lastfm._PacedNetwork(lastfm.BACKGROUND, api_key="k", api_secret="s")
    for _ in range(2_000):
        net._delay_call()
    window, most, first = 300.0, 0, 0
    for last, stamp in enumerate(slots):
        while stamp - slots[first] > window:
            first += 1
        most = max(most, last - first + 1)
    assert most / window <= 2.0, f"{most} requests in {window:.0f} s"


def _queued_behind_a_held_slot(monkeypatch, lanes):
    """Callers of `lanes` started in that order while the test holds the
    pace lock (the slot a background request already took); the order in
    which they then take their slots."""
    monkeypatch.setattr(lastfm, "time", _VirtualClock())
    monkeypatch.setattr(lastfm, "_last_call", 0.0)
    monkeypatch.setattr(lastfm, "_waiting", [0, 0, 0])
    order = []
    monkeypatch.setattr(lastfm, "_count", lambda lane: order.append(lane))
    threads = []
    with lastfm._pace_lock:
        for n, lane in enumerate(lanes):
            net = lastfm._PacedNetwork(lane, api_key="k", api_secret="s")
            t = threading.Thread(target=net._delay_call)
            t.start()
            threads.append(t)
            while sum(lastfm._waiting) < n + 1:
                pass
    for t in threads:
        t.join()
    return order


def test_a_person_takes_the_next_slot_before_the_background_drain(monkeypatch):
    """LASTFM-LAZY-1: a page waits at most for the slot already given, never
    behind the background's queue."""
    order = _queued_behind_a_held_slot(
        monkeypatch, [lastfm.BACKGROUND, lastfm.HISTORY, lastfm.PERSON])
    assert order == [lastfm.PERSON, lastfm.HISTORY, lastfm.BACKGROUND]


def test_the_scrobble_is_paced_and_never_counted(monkeypatch):
    order = _queued_behind_a_held_slot(monkeypatch, [lastfm.BACKGROUND, lastfm.SCROBBLE])
    assert order == [lastfm.BACKGROUND]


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
# `__main__` block or a `__main__.py`, a script, the launcher, an MCP server —
# may reach the two names a Last.fm request is built from. Reached is read
# statically: a unit (a function, a class, a `__main__` block, a module's own
# top-level code) reaches what its body names — nested functions and the
# imports inside it included — resolved through the module's and the
# function's own imports, through re-exports, along dotted chains, and from
# `self.x` to the enclosing class's x. An import is no edge (what a module's
# top level merely names, an app's lifespan, runs in whoever is handed it):
# instead no module's top level names an asker itself (a function it calls
# at import is not followed: that would read every name a function holds as
# run). Every desktop function counts as an entry, though desktop/p2p and
# tls_trust also run inside the backend: that fails closed — a backend path to
# Last.fm through desktop/ would be reported.

REPO = Path(__file__).resolve().parent.parent
_ASKERS = {"lastfm.LastFmService", "lastfm.lastfm_network"}
# The backend's own entries: its process is the one that asks.
_THE_BACKEND = {"backend/main.py", "backend/entrypoint.py", "desktop/backend_serve.py"}
_TOP = "<top>"


def _module_name(rel: str) -> str:
    parts = rel[:-3].split("/")
    if parts[0] in ("backend", "mcp"):
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _node_modules() -> dict:
    out = {}
    for top in ("backend", "desktop", "mcp", "scripts"):
        for f in sorted((REPO / top).rglob("*.py")):
            rel = f.relative_to(REPO).as_posix()
            if "/tests/" in rel or f.name.startswith("test_"):
                continue
            out[_module_name(rel)] = (rel, ast.parse(f.read_text(encoding="utf-8"), filename=rel))
    return out


def _imports(nodes, package: str) -> dict:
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


def _dotted(node):
    """'a.b.c' for a Name or a chain of Attributes on one, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id] + parts[::-1])


def _call_graph():
    """{unit: names it reaches}, and the entry points that are processes of
    their own. A unit is 'module.qualname', a module's `__main__` block
    'module.__main__', its top-level code 'module.<top>'."""
    modules = _node_modules()
    defs, entries, top_aliases = {}, [], {}
    for module, (rel, tree) in modules.items():
        package = module if rel.endswith("__init__.py") else module.rpartition(".")[0]
        top_aliases[module] = _imports(tree.body, package)

    def resolve(target: str, depth: int = 0) -> str:
        """Follow a re-export: 'x.Name' where module x imported Name."""
        mod, _, name = target.rpartition(".")
        if depth < 8 and mod in top_aliases and name in top_aliases[mod]:
            return resolve(top_aliases[mod][name], depth + 1)
        return target

    for module, (rel, tree) in modules.items():
        package = module if rel.endswith("__init__.py") else module.rpartition(".")[0]
        local, units = {}, []
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local[n.name] = None
                units.append((f"{module}.{n.name}", n, None))
            elif isinstance(n, ast.ClassDef):
                local[n.name] = None
                units.append((f"{module}.{n.name}", n, n.name))
                units += [(f"{module}.{n.name}.{m.name}", m, n.name) for m in n.body
                          if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        is_main = lambda n: (isinstance(n, ast.If) and ast.unparse(n.test).replace("'", '"')
                             == '__name__ == "__main__"')
        units += [(f"{module}.__main__", n, None) for n in tree.body if is_main(n)]
        top = ast.Module(body=[n for n in tree.body if not is_main(n) and not isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))], type_ignores=[])
        units.append((f"{module}.{_TOP}", top, None))
        for name, node, cls in units:
            body = list(ast.walk(node))
            aliases = {**top_aliases[module], **_imports(body, package)}
            reached = set()
            for n in body:
                chain = _dotted(n) if isinstance(n, (ast.Name, ast.Attribute)) else None
                if not chain:
                    continue
                head, _, rest = chain.partition(".")
                if head == "self" and cls and rest:
                    reached.add(f"{module}.{cls}.{rest.split('.')[0]}")
                elif head in local:
                    reached.add(f"{module}.{head}")
                    if rest:
                        reached.add(f"{module}.{head}.{rest.split('.')[0]}")
                elif head in aliases:
                    at = resolve(aliases[head])
                    reached.add(at)
                    for part in rest.split(".") if rest else ():
                        at = resolve(f"{at}.{part}")
                        reached.add(at)
            defs[name] = reached
        if rel in _THE_BACKEND:
            continue
        process_of_its_own = (rel == "backend/cli.py" or rel.startswith(("desktop/", "mcp/", "scripts/"))
                              or rel.endswith("/__main__.py"))
        entries += [u for u, _, _ in units if process_of_its_own or u.endswith(".__main__")]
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
    assert {"cli.scan", "canon.scrobbles.__main__", "scripts.host_agent.<top>"} <= set(entries)
    # The reading finds the backend's own askers, through a function-level
    # import and a thread's target alike, or it would pass by finding nothing.
    for asker in ("background_enrichment._step_missing_artists", "playback.tracker._scrobble_async",
                  "routers.artists.get_artist", "routers.genres.get_genre",
                  "playback.manager.PlaybackManager._ask_shown", "lastfm_history.start"):
        assert _reaches_an_asker(defs, asker), asker
    # Last.fm's album images are asked no more (its terms forbid storing
    # them, 4.1 and 5.1.8): a folder's outside cover is the Cover Art Archive's
    assert not _reaches_an_asker(defs, "covers.resolve_cover_for_folder")
    stray = [chain for chain in map(lambda e: _reaches_an_asker(defs, e), entries) if chain]
    stray += [f"{unit} names {sorted(names & _ASKERS)} at import" for unit, names in defs.items()
              if unit.endswith(_TOP) and unit != f"lastfm.{_TOP}" and names & _ASKERS]
    assert stray == [], "a process of its own asks Last.fm:\n" + "\n".join(stray)
