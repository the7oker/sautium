"""A console command said whole (SAUTIUM-WHERE-1, B-303): on the master the
owner typed `./sautium pair` in his home folder and got "Is a directory" —
the checkout is the folder `sautium`, its script has the same name. Every
sentence that tells a person to run one says it through one helper a side
(desktop/console_command.py, auth.js `consoleCommand`): with the node's
folder where the host agent said it, else with where to run it — and by
what the node is (B-318): a node set up by hand has no `./sautium` and
pairs from its container, a launcher's node has no console step at all."""

import ast
import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from desktop import console_command as cc
from desktop.console_command import INSTALLED_FOLDER, PAIR_IN_CONTAINER, Place, console_command
from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
AUTH_JS = REPO_ROOT / "backend" / "static" / "auth.js"
FOLDERS = ["/home/<user>/sautium", "/home/u/sautium", "/home/u/my music/sautium", "/home/u/o'neil/sautium",
           "/opt/sautium-1.0+x", "/srv/$HOME;rm"]


def console_command_js() -> str:
    """auth.js's helper as a driver defines it, reading `window.Sautium.console`."""
    src = AUTH_JS.read_text(encoding="utf-8")
    start = src.index("  const PAIR_IN_CONTAINER = ")
    return src[start:src.index("\n  };\n", start) + len("\n  };\n")]


def _agent(folder):
    return Place(cc.AGENT, folder)


def test_the_node_says_the_command_with_its_folder_or_where_to_run_it():
    assert console_command("pair", _agent("/home/<user>/sautium")) == "cd '/home/<user>/sautium' && ./sautium pair"
    assert console_command("pair", _agent("/home/u/sautium")) == "cd /home/u/sautium && ./sautium pair"
    assert console_command("hqplayer", _agent("/home/u/my music/sautium")) == (
        "cd '/home/u/my music/sautium' && ./sautium hqplayer")
    assert console_command("pair", None) == "./sautium pair in the folder Sautium was installed in"
    assert console_command("", None) == f"./sautium {INSTALLED_FOLDER}"
    assert console_command("setup --preset full", _agent("")) == (
        "./sautium setup --preset full in the folder Sautium was installed in")


# What each kind of node says for each step (B-318): None where it has no such step
_STEPS = ("pair", "", "update", "setup --preset full", "hqplayer")
_SAID = {
    cc.AGENT: {s: f"cd /home/u/sautium && ./sautium{' ' + s if s else ''}" for s in _STEPS},
    # the agent before its first answer, the Linux file without one, and a node not known (before pairing)
    "U": {s: f"./sautium{' ' + s if s else ''} {INSTALLED_FOLDER}" for s in _STEPS},
    cc.BY_HAND: {**dict.fromkeys(_STEPS), "pair": PAIR_IN_CONTAINER},
    cc.LAUNCHER: dict.fromkeys(_STEPS),
}
_PLACES = {
    "agent": (Place(cc.AGENT, "/home/u/sautium"), cc.AGENT),
    "agent before its first answer": (Place(cc.AGENT), "U"),
    "the Linux file": (Place(cc.LINUX), "U"),
    "not known": (None, "U"),
    "set up by hand": (Place(cc.BY_HAND), cc.BY_HAND),
    "a launcher's": (Place(cc.LAUNCHER), cc.LAUNCHER),
    "a launcher's copy": (Place(cc.LAUNCHER_COPY), cc.LAUNCHER),
    # a folder said by no agent is never said (a Place is built by console_place alone; held all the same)
    "a folder on the Linux file": (Place(cc.LINUX, "/home/u/sautium"), "U"),
}


def test_each_kind_of_node_says_its_own_steps():
    """B-318: the fallback "./sautium update in the folder Sautium was
    installed in" was said where no `./sautium` is — Docker Desktop on
    Windows, a launcher's node."""
    assert set(cc.KINDS) == {p.kind for p, _ in _PLACES.values() if p}
    for name, (place, said) in _PLACES.items():
        assert {s: console_command(s, place) for s in _STEPS} == _SAID[said], name


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_page_says_it_as_the_node_does():
    """The Web UI's twin: the same forms for every kind, the folder quoted
    as the node's shlex.quote quotes it — what to copy (`line`) apart from
    where to run it (`where`)."""
    places = {name: (place._asdict() if place else None) for name, (place, _) in _PLACES.items()}
    driver = ("'use strict';\nconst window = { Sautium: {} };\n" + console_command_js()
              + "const out = { kinds: {}, known: [] };\n"
              + f"for (const [name, place] of Object.entries({json.dumps(places)})) {{ "
              + "window.Sautium.console = place; out.kinds[name] = {}; "
              + f"for (const s of {json.dumps(_STEPS)}) out.kinds[name][s] = consoleCommand(s); }}\n"
              + f"for (const f of {json.dumps(FOLDERS)}) {{ window.Sautium.console = {{ kind: 'agent', folder: f }}; "
              + "out.known.push(consoleCommand('pair')); }\n"
              + "delete window.Sautium.console; out.unknown = consoleCommand('pair');\n"
              + "process.stdout.write(JSON.stringify(out));")
    out = json.loads(subprocess.run([NODE, "-e", driver], capture_output=True, text=True, check=True,
                                    timeout=30).stdout)
    assert out["unknown"] == {"line": "./sautium pair", "where": INSTALLED_FOLDER,
                              "said": f"./sautium pair {INSTALLED_FOLDER}"}
    for name, (place, _) in _PLACES.items():
        for step in _STEPS:
            said = out["kinds"][name][step]
            node = console_command(step, place)
            assert (said and said["said"]) == node, (name, step)
            if said:
                # the line to copy is the command, the rest where to run it
                assert said["said"] == (f"{said['line']} {said['where']}" if said["where"] else said["line"])
    for folder, said in zip(FOLDERS, out["known"]):
        whole = console_command("pair", _agent(folder))
        assert said == {"line": whole, "where": "", "said": whole}
        # what the shell reads back is the folder itself
        assert shlex.split(said["line"])[:2] == ["cd", folder]


def test_the_container_named_in_pairing_is_every_compose_files_backend():
    """`docker exec sautium-backend …` needs neither the clone's folder nor
    its compose file only while every compose file names the backend's
    container so, and binds the code where `python -m pairing` finds it."""
    yaml = pytest.importorskip("yaml")
    files = sorted(REPO_ROOT.glob("docker-compose*.yml"))
    assert [f.name for f in files] == ["docker-compose.mac.yml", "docker-compose.pi.yml",
                                       "docker-compose.wsl.yml", "docker-compose.yml"]
    for path in files:
        backend = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["backend"]
        assert backend["container_name"] == "sautium-backend", path.name
        assert "./backend:/app:ro" in backend["volumes"], path.name
    assert PAIR_IN_CONTAINER == "docker exec sautium-backend python -m pairing"
    assert (REPO_ROOT / "backend" / "pairing.py").is_file()
    for dockerfile in ("Dockerfile", "Dockerfile.mac"):
        lines = (REPO_ROOT / "backend" / dockerfile).read_text(encoding="utf-8").splitlines()
        assert [line for line in lines if line.startswith("WORKDIR")][-1] == "WORKDIR /app", dockerfile


# -- no bare command anywhere a person reads one -----------------------------------------------

# The console itself (`./sautium` → scripts/setup.py) is said to the person
# who has just run it there; README and docs/ speak from the clone's own
# folder (`cd sautium && ./sautium`). Comments and docstrings name the
# command, they tell no one to run it.
_SCANNED = ("backend", "desktop", "mcp", "scripts")
_CONSOLE = REPO_ROOT / "scripts" / "setup.py"


def _python_said(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = {id(node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str) and "./sautium" in node.value
                and id(node) not in docs):
            yield node.lineno, node.value


def _js_said(path: Path):
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        code = re.sub(r"(^|\s)//.*$", "", line)
        if code.lstrip().startswith(("*", "/*")):
            continue
        if "./sautium" in code:
            yield number, code.strip()


def test_every_sentence_says_the_command_through_the_helper():
    said = []
    for top in _SCANNED:
        for path in sorted((REPO_ROOT / top).rglob("*.py")):
            if path == _CONSOLE or "node_modules" in path.parts:
                continue
            said += [(str(path.relative_to(REPO_ROOT)), n, v) for n, v in _python_said(path)]
    static = REPO_ROOT / "backend" / "static"
    for path in sorted([*static.rglob("*.js"), *static.rglob("*.html")]):
        if "vendor" in path.parts:
            continue
        said += [(str(path.relative_to(REPO_ROOT)), n, v) for n, v in _js_said(path)]
    assert sorted((f, v) for f, _, v in said) == [
        ("backend/static/auth.js", 'const line = args ? "./sautium " + args : "./sautium";'),
        ("desktop/console_command.py", "./sautium"),
        ("desktop/console_command.py", "./sautium "),     # an f-string's constant part
    ], said


def test_the_test_sees_a_bare_command_where_one_is_said(tmp_path):
    """The scan above is no blind spot: a string, an f-string's part and a
    page's line are each found; a docstring and a comment are not."""
    py = tmp_path / "words.py"
    py.write_text('"""Run ./sautium pair."""\n# ./sautium pair\nA = "run ./sautium pair"\n'
                  'def f(x):\n    """./sautium x"""\n    return f"run ./sautium {x}"\n')
    assert [v for _, v in _python_said(py)] == ["run ./sautium pair", "run ./sautium "]
    js = tmp_path / "page.js"
    js.write_text("// ./sautium pair\n  /* ./sautium\n   * ./sautium pair\n"
                  "const a = 'run ./sautium pair'; // ./sautium\nfetch('http://x/./sautium');\n")
    assert [v for _, v in _js_said(js)] == ["const a = 'run ./sautium pair';", "fetch('http://x/./sautium');"]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_host_code_refusal_and_its_note_say_where_the_link_is_printed():
    """A decision on who the node is, on an account with no password: the
    node's refusal and the page's note under its form say where the host's
    link comes from, by what the node is (B-318) — a command said whole is
    the one to run, one said with where to run it keeps the container's way
    beside it, and a launcher's window shows its own code."""
    import sys
    sys.path.insert(0, str(REPO_ROOT / "backend"))
    from routers import auth
    head = "This node has no password: open this page from the computer that runs Sautium"
    tail = ", or scan its QR code, and do it within a few minutes"
    refusals = {
        "agent": f"{head} (the link printed by cd /home/u/sautium && ./sautium pair){tail}",
        "the Linux file": (f"{head} (on a Docker node, the link printed by ./sautium pair {INSTALLED_FOLDER}, "
                           f"or by {PAIR_IN_CONTAINER}){tail}"),
        "set up by hand": f"{head} (the link printed by {PAIR_IN_CONTAINER}){tail}",
        "a launcher's": f"{head}{tail}",
    }
    for name, said in refusals.items():
        assert auth.host_code_needed(_PLACES[name][0]) == said, name
    shell = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
    start = shell.index("  const stepUpHostNote = () => ")
    note = shell[start:shell.index("\n  };\n", start) + len("\n  };\n")]
    places = {name: _PLACES[name][0]._asdict() for name in refusals}
    driver = ("'use strict';\nconst window = { Sautium: {} };\n" + console_command_js()
              + "window.Sautium.consoleCommand = consoleCommand;\n"
              + "window.Sautium.PAIR_IN_CONTAINER = PAIR_IN_CONTAINER;\n" + note
              + "const out = { unknown: stepUpHostNote() };"
              + f"for (const [name, place] of Object.entries({json.dumps(places)})) {{ "
              + "window.Sautium.console = place; out[name] = stepUpHostNote(); }"
              + " process.stdout.write(JSON.stringify(out));")
    out = json.loads(subprocess.run([NODE, "-e", driver], capture_output=True, text=True, check=True,
                                    timeout=30).stdout)
    page = "This node has no password, so the computer that runs Sautium vouches for this: open this page from there"
    for name, said in refusals.items():
        # the note is the refusal's twin, its words from the same place
        assert out[name] == said.replace(head, page) + ".", name
    assert out["unknown"] == out["the Linux file"]
