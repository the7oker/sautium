"""One pace per process for every request to the network's Last.fm Worker
(backend/lastfm._take_slot): the spacing under parallel callers, Last.fm's
own average (API terms 4.4) kept by the node whatever the Worker does, a
person's slot ahead of the history's walk and the background's drain, and a
lane the Worker told to come back later waiting out of the queue — holding
no other lane — or giving up past its patience. Pure logic — no network, no
database, and no wall time: the pace runs on a virtual clock its sleeps
move. And the reading of one artist answer, as the Worker shapes it.
"""

import ast
import threading
from pathlib import Path

import pytest

import lastfm


class _VirtualClock:
    """`lastfm.time` for a test: a sleep moves the clock instead of waiting
    — one of at least `held` seconds first waits for `release`."""

    def __init__(self, held: float = float("inf")):
        self.now = 1_000.0
        self.held = held
        self.release = threading.Event()
        self.holding = threading.Event()
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if seconds >= self.held:
            self.holding.set()
            assert self.release.wait(30)
        with self._lock:
            self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    c = _VirtualClock()
    monkeypatch.setattr(lastfm, "time", c)
    monkeypatch.setattr(lastfm, "_last_call", 0.0)
    monkeypatch.setattr(lastfm, "_waiting", [0, 0, 0])
    monkeypatch.setattr(lastfm, "_busy_until", {})
    return c


@pytest.fixture
def slots(clock, monkeypatch):
    """Every slot given, (the lane of the thread that took it, its time),
    noted under the pace lock as it is taken."""
    taken = []
    stamp = lastfm._stamp

    def noted():
        stamp()
        taken.append((threading.current_thread().name, lastfm._last_call))
    monkeypatch.setattr(lastfm, "_stamp", noted)
    return taken


def _take(lane, times=1):
    for _ in range(times):
        lastfm._take_slot(lane)


def _thread(lane, times=1) -> threading.Thread:
    t = threading.Thread(target=_take, args=(lane, times), name=lane.ledger, daemon=True)
    t.start()
    return t


def test_parallel_callers_never_share_a_slot(slots):
    lanes = (lastfm.PERSON, lastfm.HISTORY, lastfm.BACKGROUND, lastfm.SCROBBLE)
    threads = [_thread(lanes[n % 4], 2) for n in range(8)]
    for t in threads:
        t.join(30)
    stamps = [at for _, at in slots]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) == 16
    assert min(gaps) >= lastfm._PACE_S - 1e-9


def test_no_five_minutes_average_two_requests_a_second(slots):
    """Last.fm's API terms, 4.4: "an average of two requests per second over
    any rolling five-minute period". Requests that answer at once are the
    worst case: the pace alone spaces them — the node's, as the Worker's."""
    _take(lastfm.BACKGROUND, 2_000)
    stamps = [at for _, at in slots]
    window, most, first = 300.0, 0, 0
    for last, stamp in enumerate(stamps):
        while stamp - stamps[first] > window:
            first += 1
        most = max(most, last - first + 1)
    assert most / window <= 2.0, f"{most} requests in {window:.0f} s"


def _queued_behind_a_held_slot(lanes, slots) -> list:
    """Callers of `lanes` started in that order while the test holds the
    pace lock (the slot a background request already took); the order in
    which they then take their slots."""
    threads = []
    with lastfm._pace_lock:
        for n, lane in enumerate(lanes):
            threads.append(_thread(lane))
            while sum(lastfm._waiting) < n + 1:
                pass
    for t in threads:
        t.join(30)
    return [lane for lane, _ in slots]


def test_a_person_takes_the_next_slot_before_the_background_drain(slots):
    """LASTFM-LAZY-1: a page waits at most for the slot already given, never
    behind the background's queue."""
    order = _queued_behind_a_held_slot([lastfm.BACKGROUND, lastfm.HISTORY, lastfm.PERSON], slots)
    assert order == ["person", "history", "background"]


def test_a_scrobble_waits_for_no_queue_but_the_slot_given(slots):
    order = _queued_behind_a_held_slot([lastfm.BACKGROUND, lastfm.SCROBBLE], slots)
    assert order == ["scrobble", "background"]


def test_a_lane_told_to_come_back_later_waits_out_of_the_queue(clock, slots):
    """The Worker's 429 for the lookups: a person's page waits its seconds,
    within its patience, holding neither the pace nor the history's walk,
    which takes its slots meanwhile."""
    clock.held = 10
    lastfm._busy_until[lastfm.PERSON] = clock.now + 15
    person = _thread(lastfm.PERSON)
    assert clock.holding.wait(30)
    history = _thread(lastfm.HISTORY, 2)
    history.join(30)
    assert not history.is_alive() and [lane for lane, _ in slots] == ["history", "history"]

    clock.release.set()
    person.join(30)
    assert [lane for lane, _ in slots] == ["history", "history", "person"]
    assert slots[-1][1] >= lastfm._busy_until[lastfm.PERSON]


def test_a_background_lookup_told_to_wait_holds_no_page(clock, slots):
    """LASTFM-WORKER-2: the Worker keeps the last quarter of the lookups for
    the persons, and tells a background lookup to come back in up to an
    hour; that word is the background's alone — an opened page still asks."""
    lastfm._busy_until[lastfm.BACKGROUND] = clock.now + 3_600
    page = _thread(lastfm.PAGE)
    page.join(30)
    assert not page.is_alive() and [lane for lane, _ in slots] == ["person"]
    with pytest.raises(lastfm.WorkerBusy):
        lastfm._take_slot(lastfm.BACKGROUND)


@pytest.mark.parametrize("lane, busy", [(lastfm.PERSON, 21.0), (lastfm.BACKGROUND, 121.0),
                                        (lastfm.SCROBBLE, 1.0), (lastfm.NOW_PLAYING, 1.0)])
def test_past_its_patience_a_lane_gives_up_at_once(clock, slots, lane, busy):
    lastfm._busy_until[lane] = clock.now + busy
    with pytest.raises(lastfm.WorkerBusy) as raised:
        lastfm._take_slot(lane)
    assert raised.value.retry_after == busy and slots == [] and clock.now == 1_000.0
    assert lastfm._waiting == [0, 0, 0]


# --- one answer, as the Worker shapes it ----------------------------------------

def test_one_get_info_answer_carries_bio_stats_page_and_mbid():
    info = lastfm._artist_info({
        "name": "Sade", "mbid": "2f9ecbed-27be-40e6-abca-6de49d50299e",
        "url": "https://www.last.fm/music/Sade", "listeners": 2345678, "playcount": 98765432,
        "bio": {"summary": "Sade is an English band.", "content": "Sade is an English band formed in London."}})
    assert info == {
        "bio": {"summary": "Sade is an English band.",
                "content": "Sade is an English band formed in London.",
                "url": "https://www.last.fm/music/Sade"},
        "stats": {"listeners": 2345678, "playcount": 98765432},
        "mbid": "2f9ecbed-27be-40e6-abca-6de49d50299e",
    }


def test_an_artist_without_mbid_or_bio_reads_as_none():
    info = lastfm._artist_info({"name": "X", "mbid": "", "url": "", "listeners": 3, "playcount": 4,
                                "bio": {"summary": "", "content": ""}})
    assert info["mbid"] is None and info["bio"] == {"summary": None, "content": None, "url": None}
    assert info["stats"] == {"listeners": 3, "playcount": 4}


# --- One process on a node asks Last.fm: the backend -------------------------
#
# 4.4 counts the node's requests, and the pace is one per process: a second
# process asking the Worker at its own pace would double the node's rate. So
# no entry point that starts a process of its own — a CLI command, a module's
# `__main__` block or a `__main__.py`, a script, the launcher, an MCP server —
# may reach the one function every request to the Worker is made by. Reached is read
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
_ASKERS = {"lastfm._ask_worker"}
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
    for asker in ("background_enrichment._step_missing_artists", "playback.tracker._lastfm_report",
                  "routers.artists.get_artist", "routers.genres.get_genre",
                  "playback.manager.PlaybackManager._ask_shown", "lastfm_history.start",
                  "lastfm_scrobbles.start", "lastfm_auth.callback"):
        assert _reaches_an_asker(defs, asker), asker
    # Last.fm's album images are asked no more (its terms forbid storing
    # them, 4.1 and 5.1.8): a folder's outside cover is the Cover Art Archive's
    assert not _reaches_an_asker(defs, "routers.covers.get_cover_by_media")
    stray = [chain for chain in map(lambda e: _reaches_an_asker(defs, e), entries) if chain]
    stray += [f"{unit} names {sorted(names & _ASKERS)} at import" for unit, names in defs.items()
              if unit.endswith(_TOP) and unit != f"lastfm.{_TOP}" and names & _ASKERS]
    assert stray == [], "a process of its own asks Last.fm:\n" + "\n".join(stray)
