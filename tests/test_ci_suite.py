"""The suite's own rules on GitHub's runners (scripts/ci/suite.py): every test
file runs in one shard, and the join says green only of a run that ran whole.
And what a checkout reads of a run with no sign-in (scripts/ci/remote.py).
"""
import importlib.util
import json
import os
import re
import subprocess
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = (REPO / ".github" / "workflows" / "suite.yml").read_text(encoding="utf-8")
OF = len(re.search(r"shard: \[([\d, ]+)\]", WORKFLOW)[1].split(","))


def _script(name):
    spec = importlib.util.spec_from_file_location(f"sautium_ci_{name}", REPO / "scripts" / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite, remote = _script("suite"), _script("remote")


@pytest.fixture(autouse=True)
def on_no_runner(monkeypatch):
    for name in ("GITHUB_ACTIONS", "GITHUB_API_URL"):
        monkeypatch.delenv(name, raising=False)


def test_every_test_file_runs_whole_in_one_place():
    units = [unit for shard in suite.plan(REPO, OF) for unit in shard if not unit.env]
    pieces = {}
    for unit in units:
        for path in unit.files:
            pieces.setdefault(path, []).append(unit.part or (1, 1))
    there = {str(p.relative_to(REPO)) for top, walk in (("tests", "rglob"), ("backend", "glob"))
             for p in getattr(REPO / top, walk)("test_*.py")}
    assert set(pieces) == there
    for path, parts in pieces.items():
        assert sorted(parts) == [(k, len(parts)) for k in range(1, len(parts) + 1)], path


def test_a_files_pieces_hold_each_test_once_in_its_order():
    ids = [f"t::{n}" for n in range(40)]
    pieces = suite.cut(ids, {"t::0": 50.0, "t::39": 3.0}, 100.0, 3)
    assert [i for piece in pieces for i in piece] == ids and pieces[0] == ["t::0"]


def _green(unit):
    row = {"label": unit.label, "verdict": "green", "counts": {"passed": 1}, "seconds": 2.0,
           "cases": [(path, f"{path}::test_it", "passed", 1.0, "") for path in unit.files]}
    return {**row, "listed": "one list"} if unit.part else row


@pytest.fixture
def joined(tmp_path, capsys):
    """The join over made-up reports of every shard: (its exit, verdict.md)."""
    def join(edit=lambda shard, rows: rows, without=()):
        for n, units in enumerate(suite.plan(REPO, OF), 1):
            if n not in without:
                (tmp_path / f"shard-{n}").mkdir()
                (tmp_path / f"shard-{n}" / "report.json").write_text(json.dumps(
                    {"shard": n, "of": OF, "lanes": 4, "seconds": 9.0, "rows": edit(n, [_green(u) for u in units])}))
        code = suite.cmd_join(types.SimpleNamespace(dir=str(tmp_path)))
        return code, (tmp_path / "verdict.md").read_text(encoding="utf-8")
    return join


def test_a_run_of_all_that_was_planned_is_green(joined, tmp_path):
    code, said = joined()
    assert code == 0 and said.startswith("# green: ")
    assert set(json.loads((tmp_path / "seconds.json").read_text())) == {"files", "tests"}


def _first(what):
    def edit(shard, rows):
        return what(rows) if shard == 1 else rows
    return edit


def _killed(rows):
    rows[0].update(verdict="killed: over 2048 MB", tail=["its last words"])
    return rows


def _left_behind(rows):
    block = next(row for row in rows if len({path for path, *_ in row["cases"]}) > 1)
    path = block["cases"][0][0]
    block.update(verdict="failed (exit 1)", alone=[{**block, "label": path, "verdict": "green", "cases": []}])
    return rows


@pytest.mark.parametrize("edit, without, why", [
    (None, (2,), "did not run"),
    (_first(lambda rows: rows[1:]), (), "did not run"),
    (_first(_killed), (), "killed: over 2048 MB"),
    (_first(_left_behind), (), "green alone: another file of it left something behind"),
], ids=["a shard left no report", "a container never ran", "a container was killed", "red beside others only"])
def test_a_run_that_was_not_whole_or_not_clean_is_red(joined, tmp_path, edit, without, why):
    code, said = joined(edit or (lambda shard, rows: rows), without)
    assert code == 1 and said.startswith("# red: ")
    assert [line for line in said.splitlines() if line.startswith("- **") and why in line]
    told = (tmp_path / "reds.md").read_text(encoding="utf-8")
    assert (why in told) == (why != "did not run") and ("    its last words\n" in told) == why.startswith("killed")


def test_the_verdict_is_a_word_of_the_api_one_line_whatever_it_holds(capsys):
    suite.annotate("error", "verdict", "# red: 100 %\n- **a**: b\n" + "x" * 9000)
    said = capsys.readouterr().out
    assert said.startswith("::error title=verdict::# red: 100 %25%0A- **a**: b%0Axx")
    assert said.count("\n") == 1 and len(said) < 4100


# ─── a checkout's side ───────────────────────────────────────────────────

SHA = "a" * 40


def _api(run, notes=()):
    """GitHub's answers to no sign-in about a public repository's one run."""
    jobs = [{"name": "shard 1", "id": 1, "status": "completed", "conclusion": "failure"},
            {"name": "verdict", "id": 2, "status": run["status"], "conclusion": run["conclusion"]}]
    other = {**run, "path": ".github/workflows/other.yml", "run_number": 99}
    return {"o/r": {"private": False}, f"o/r/actions/runs?head_sha={SHA}": {"workflow_runs": [other, run]},
            "o/r/actions/runs/7/jobs?per_page=100": {"jobs": jobs}, "o/r/check-runs/2/annotations": list(notes)}.get


@pytest.mark.parametrize("status, conclusion, code", [
    ("completed", "success", remote.GREEN), ("completed", "failure", remote.RED),
    ("completed", "cancelled", remote.RED), ("in_progress", None, remote.NOT_OVER)])
def test_a_public_runs_verdict_is_read_with_no_sign_in(monkeypatch, capsys, status, conclusion, code):
    run = {"id": 7, "run_number": 3, "path": remote.WORKFLOW, "status": status, "conclusion": conclusion,
           "html_url": "https://github.com/o/r/actions/runs/7"}
    words = [{"title": "", "message": "Process completed with exit code 1."},
             {"title": "verdict", "message": "# what the join said"}] if conclusion in ("success", "failure") else []
    monkeypatch.setattr(remote, "ask", _api(run, words))
    monkeypatch.setattr(remote, "git", lambda *args: "https://github.com/o/r.git")
    assert remote.verdict("origin", SHA) == code
    said = capsys.readouterr().out
    assert run["html_url"] in said and ("# what the join said" in said) == bool(words)


def _git(where, *args):
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("said, code", [("# green: 3 passed\n\n- **kept**\n", remote.GREEN),
                                        ("# red: 1 failed\n\n- **a**: b\n", remote.RED), (None, remote.RED)])
def test_a_private_runs_verdict_is_a_note_that_git_fetches(tmp_path, monkeypatch, said, code):
    """The workflow's own lines write it, on a clone as the runner has one."""
    here, there, runner = tmp_path / "here", tmp_path / "there.git", tmp_path / "runner"
    subprocess.run(["git", "init", "-q", "--bare", str(there)], check=True)
    subprocess.run(["git", "init", "-q", str(here)], check=True)
    _git(here, "commit", "-q", "--allow-empty", "-m", "one")
    commit = _git(here, "rev-parse", "HEAD")
    _git(here, "push", "-q", str(there), "HEAD:refs/heads/suite/x")
    monkeypatch.setattr(remote, "REPO", here)
    assert remote.of_the_note(str(there), commit)[0] == remote.NOT_OVER

    subprocess.run(["git", "clone", "-q", "-b", "suite/x", "--depth", "1", there.as_uri(), str(runner)], check=True)
    if said:
        (runner / "verdict").mkdir()
        (runner / "verdict" / "verdict.md").write_text(said)
        if code == remote.RED:
            (runner / "verdict" / "reds.md").write_text("\n## a: b\n\n    E   assert 1 == 2\n")
    lines = re.search(r"- name: note\n +run: \|\n((?: {10}.*\n)+)", WORKFLOW)[1]
    subprocess.run(["bash", "-e", "-c", lines], cwd=runner, check=True, capture_output=True,
                   env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GITHUB_SHA": commit})
    got, words = remote.of_the_note(str(there), commit)
    reds = "\n\n## a: b\n\n    E   assert 1 == 2" if said and code == remote.RED else ""
    assert got == code and words == (said or "# red: no verdict was written").strip() + reds


def test_a_private_repositorys_job_alone_may_write():
    """The jobs that run the tests hold a token that reads, and only a
    private repository's last job ever holds one that writes."""
    yaml = pytest.importorskip("yaml")
    flow = yaml.safe_load(WORKFLOW)
    assert flow["permissions"] == {"contents": "read"}
    writes = {name: job for name, job in flow["jobs"].items() if "permissions" in job}
    assert list(writes) == ["note"] and writes["note"]["permissions"] == {"contents": "write"}
    assert "github.event.repository.private" in writes["note"]["if"]
    assert "suite.py" not in json.dumps(writes["note"])
    assert not {"pull_request", "pull_request_target"} & set(flow[True])
    assert all(re.search(r"uses: actions/[\w-]+@[0-9a-f]{40}  # v", line) for line in WORKFLOW.splitlines()
               if "uses:" in line)
