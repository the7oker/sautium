"""The page's side of the search session (MODELS-ON-DEMAND-1), under Node:
app-shell.js's own `libraryWake.sayModels` and `rerunWarmedDiscovery`.

- The session is said once a connection has a name, when it changes, and
  once to each new connection while there is one; none is said to a new
  connection while there is none.
- The last `models` heard is kept.
- A search that answered `warming` runs again by itself once every model it
  waited for is loaded; a load that ended without its model is said in the
  search's own note on a change heard, never off a state older than the
  answer, and the search is not run again.
Skipped where Node is not.
"""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SHELL = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _object(name: str) -> str:
    start = SHELL.index(f"\n  const {name} = {{\n") + 1
    return SHELL[start:SHELL.index("\n  };\n", start) + len("\n  };")]


def _function(name: str) -> str:
    start = SHELL.index(f"\n  function {name}(") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def _line(start: str) -> str:
    at = SHELL.index(start)
    return SHELL[at:SHELL.index("\n", at)]


def _run(scenario: str) -> list:
    script = "\n".join([
        "'use strict';",
        "const log = [];",
        "const listeners = {};",
        "const window = { sseStream: () => ({ abort() {} }),",
        "                 addEventListener: (n, f) => { listeners[n] = f; } };",
        "function fetch(url, init) { log.push([url, JSON.parse(init.body)]); return Promise.resolve(); }",
        "const DISCOVERY_MODEL_FAILED = 'FAILED';",
        "let _discoveryScreen = null;",
        "let reruns = 0;",
        "function triggerDiscoverySearch() { reruns += 1; }",
        _object("libraryWake"),
        _function("rerunWarmedDiscovery"),
        _line("window.addEventListener('sautium:wake'"),
        "const heard = (type, data) => libraryWake._heard({ type, data: JSON.stringify(data) });",
        scenario,
    ])
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_session_is_said_to_each_connection_while_there_is_one():
    said = _run("""
        libraryWake.sayModels({ scope: 'sound', non_ascii: false });     // no connection yet
        heard('stream', { id: 'a'.repeat(16) });
        libraryWake.sayModels({ scope: 'sound', non_ascii: false });     // the same word: nothing
        libraryWake.sayModels({ scope: 'sound', non_ascii: true });      // a non-English query
        heard('stream', { id: 'b'.repeat(16) });                         // a new connection: said again
        libraryWake.sayModels(null);                                     // the screen left
        heard('stream', { id: 'c'.repeat(16) });                         // nothing to say to a new one
        heard('models', { loaded: ['clap'], loading: [] });
        const kept = libraryWake.models;
        libraryWake.sayModels({ scope: 'bio', non_ascii: false });       // a new session forgets it
        console.log(JSON.stringify([log.map(([u, b]) => [b.stream[0], b.scope, b.non_ascii, b.seq]).slice(0, 4),
                                    kept, libraryWake.models]));
    """)
    assert said == [[["a", "sound", False, 1], ["a", "sound", True, 2], ["b", "sound", True, 3],
                     ["b", None, False, 4]],
                    {"loaded": ["clap"], "loading": []}, None]


def _screen(warming_for: str) -> str:
    return f"""
        const notes = [{{ textContent: 'loading' }}];
        const emptyP = {{ textContent: 'loading' }};
        _discoveryScreen = {{ isConnected: true, _warmingFor: {warming_for}, _warmingQueryId: 7,
                             _activeQueryId: 7,
                             querySelectorAll: () => notes, querySelector: () => emptyP }};
    """


def test_a_warming_search_runs_again_once_its_models_are_in():
    out = _run(_screen("['clap', 'enrichment']") + """
        libraryWake.models = { loaded: ['clap'], loading: ['enrichment'] };
        rerunWarmedDiscovery(false);                 // the answer: one still loading
        const before = reruns;
        libraryWake.models = { loaded: ['clap', 'enrichment'], loading: [] };
        rerunWarmedDiscovery(true);                  // the change heard: both in
        rerunWarmedDiscovery(true);                  // and once only
        console.log(JSON.stringify([before, reruns, _discoveryScreen._warmingFor, notes[0].textContent]));
    """)
    assert out == [0, 1, None, "loading"]


def test_a_load_that_ended_without_its_model_is_said_not_retried():
    out = _run(_screen("['enrichment']") + """
        // the state kept from before the answer says nothing loads: not judged off it
        libraryWake.models = { loaded: [], loading: [] };
        rerunWarmedDiscovery(false);
        const pending = _discoveryScreen._warmingFor !== null;
        heard('models', { loaded: ['clap'], loading: [] });   // a change heard: that load ended without it
        rerunWarmedDiscovery(true);
        console.log(JSON.stringify([pending, reruns, notes[0].textContent, emptyP.textContent,
                                    _discoveryScreen._warmingFor]));
    """)
    assert out == [True, 0, "FAILED", "FAILED", None]


def test_a_search_typed_since_is_not_run_again():
    out = _run(_screen("['clap']") + """
        _discoveryScreen._activeQueryId = 8;          // the person typed again meanwhile
        libraryWake.models = { loaded: ['clap'], loading: [] };
        rerunWarmedDiscovery(true);
        console.log(JSON.stringify([reruns, _discoveryScreen._warmingFor]));
    """)
    assert out == [0, None]


def test_a_page_back_from_a_trip_says_its_session_to_the_new_connection_alone():
    """auth.js re-opens every stream on `sautium:wake`: the old connection is
    being dropped, and a word said to it would hold models for nobody."""
    said = _run("""
        heard('stream', { id: 'a'.repeat(16) });
        libraryWake.sayModels({ scope: 'lyrics', non_ascii: false });
        listeners['sautium:wake']();                                     // back from a trip
        libraryWake.sayModels({ scope: 'bio', non_ascii: false });       // the page's own handler after it
        const before = log.length;
        heard('stream', { id: 'b'.repeat(16) });                         // the new connection
        console.log(JSON.stringify([before, log.map(([u, b]) => [b.stream[0], b.scope])]));
    """)
    assert said == [1, [["a", "lyrics"], ["b", "bio"]]]
