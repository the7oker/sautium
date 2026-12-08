"""A console command said whole (SAUTIUM-WHERE-1, B-303): on the master the
owner typed `./sautium pair` in his home folder and got "Is a directory" —
the checkout is the folder `sautium`, its script has the same name. Every
sentence that tells a person to run one says it through one helper a side
(desktop/console_command.py, auth.js `consoleCommand`): with the node's
folder where the host agent said it, else with where to run it."""

import ast
import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from desktop.console_command import INSTALLED_FOLDER, console_command
from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
AUTH_JS = REPO_ROOT / "backend" / "static" / "auth.js"
FOLDERS = ["/home/<user>/sautium", "/home/u/sautium", "/home/u/my music/sautium", "/home/u/o'neil/sautium",
           "/opt/sautium-1.0+x", "/srv/$HOME;rm"]


def console_command_js() -> str:
    """auth.js's helper as a driver defines it, reading `window.Sautium.folder`."""
    src = AUTH_JS.read_text(encoding="utf-8")
    start = src.index("  const consoleCommand = (args) => {")
    return src[start:src.index("\n  };\n", start) + len("\n  };\n")]


def test_the_node_says_the_command_with_its_folder_or_where_to_run_it():
    assert console_command("pair", "/home/<user>/sautium") == "cd '/home/<user>/sautium' && ./sautium pair"
    assert console_command("pair", "/home/u/sautium") == "cd /home/u/sautium && ./sautium pair"
    assert console_command("hqplayer", "/home/u/my music/sautium") == (
        "cd '/home/u/my music/sautium' && ./sautium hqplayer")
    assert console_command("pair", None) == "./sautium pair in the folder Sautium was installed in"
    assert console_command("", None) == f"./sautium {INSTALLED_FOLDER}"
    assert console_command("setup --preset full", "") == (
        "./sautium setup --preset full in the folder Sautium was installed in")


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_page_says_it_as_the_node_does():
    """The Web UI's twin: the same two forms, the folder quoted as the
    node's shlex.quote quotes it — what to copy (`line`) apart from where
    to run it (`where`)."""
    driver = ("'use strict';\nconst window = { Sautium: {} };\n" + console_command_js()
              + "const out = { unknown: consoleCommand('pair'), known: [] };\n"
              + f"for (const f of {json.dumps(FOLDERS)}) {{ window.Sautium.folder = f; "
              + "out.known.push(consoleCommand('pair')); }\n"
              + "window.Sautium.folder = null; out.none = consoleCommand('update');\n"
              + "process.stdout.write(JSON.stringify(out));")
    out = json.loads(subprocess.run([NODE, "-e", driver], capture_output=True, text=True, check=True,
                                    timeout=30).stdout)
    assert out["unknown"] == {"line": "./sautium pair", "where": INSTALLED_FOLDER,
                              "said": f"./sautium pair {INSTALLED_FOLDER}"}
    assert out["none"]["said"] == console_command("update", None)
    for folder, said in zip(FOLDERS, out["known"]):
        assert said == {"line": console_command("pair", folder), "where": "", "said": console_command("pair", folder)}
        # what the shell reads back is the folder itself
        assert shlex.split(said["line"])[:2] == ["cd", folder]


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
    link comes from — with the folder on a paired page that heard it."""
    import sys
    sys.path.insert(0, str(REPO_ROOT / "backend"))
    from routers import auth
    assert auth.host_code_needed("/home/u/sautium") == (
        "This node has no password: open this page from the computer that runs Sautium (on a Docker node, the "
        "link printed by cd /home/u/sautium && ./sautium pair, or by python -m pairing in its container), or "
        "scan its QR code, and do it within a few minutes")
    assert f"the link printed by ./sautium pair {INSTALLED_FOLDER}, or by" in auth.host_code_needed(None)
    shell = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
    start = shell.index("  const stepUpHostNote = () => ")
    note = shell[start:shell.index(";\n", start) + 2]
    driver = ("'use strict';\nconst window = { Sautium: {} };\n" + console_command_js()
              + "window.Sautium.consoleCommand = consoleCommand;\n" + note
              + "const out = [stepUpHostNote()]; window.Sautium.folder = '/home/u/sautium';"
              + " out.push(stepUpHostNote()); process.stdout.write(JSON.stringify(out));")
    unknown, known = json.loads(subprocess.run([NODE, "-e", driver], capture_output=True, text=True, check=True,
                                               timeout=30).stdout)
    assert known == ("This node has no password, so the computer that runs Sautium vouches for this: open this "
                     "page from there (on a Docker node, the link printed by cd /home/u/sautium && ./sautium pair, "
                     "or by python -m pairing in its container), or scan its QR code, and do it within a few "
                     "minutes.")
    assert f"the link printed by ./sautium pair {INSTALLED_FOLDER}, or by" in unknown
