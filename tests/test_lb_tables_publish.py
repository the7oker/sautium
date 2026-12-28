"""scripts/lb-tables-publish.sh against a GitHub that is a folder: what it creates, what it checks, and which releases
it takes away. Nothing here reaches the network: `curl` is the test's own."""

import hashlib
import json
import os
import shutil
import subprocess
import sys

import pytest

from tests.conftest import REPO_ROOT

pytestmark = pytest.mark.skipif(not all(map(shutil.which, ("bash", "sha256sum"))), reason="no bash or sha256sum")
VERSION = "20261215-000003"
NAME = f"listenbrainz-statistics-tables-{VERSION}.tar"

CURL = '''#!{python}
import json, re, sys
from pathlib import Path
hub, args = Path({hub!r}), sys.argv[1:]
url = next(a for a in args if a.startswith("https://"))
method = args[args.index("-X") + 1] if "-X" in args else "GET"
said = json.loads((hub / "state.json").read_text())
with open(hub / "asked", "a") as f:
    f.write(json.dumps([method, url.split("the7oker/sautium/")[1], any("Bearer" in a for a in args)]) + "\\n")
found = re.search(r"/releases/tags/(.+)$", url)
if said.get("down"):
    print("\\n503", end="") if "-w" in args else sys.exit(22)
elif found:
    release = said["releases"].get(found[1])
    print((json.dumps(release) + "\\n200") if release else "{{}}\\n404", end="")
elif "matching-refs" in url:
    print(json.dumps([{{"ref": "refs/tags/" + t}} for t in said["tags"]]))
elif method == "DELETE":
    what = url.rsplit("/", 1)[1]
    said["releases"] = {{t: r for t, r in said["releases"].items() if str(r["id"]) != what}}
    said["tags"] = [t for t in said["tags"] if t != what]
elif "/assets?name=" in url:
    source = Path(next(a for a in args if a.startswith("@"))[1:])
    (hub / "asset").write_bytes(said.get("spoils", "").encode() or source.read_bytes())
elif method == "POST":
    made = json.loads(args[args.index("-d") + 1])
    assert made["make_latest"] == "false"
    said["releases"][made["tag_name"]] = {{"id": 99, "assets": []}}
    said["tags"].append(made["tag_name"])
    print(json.dumps(said["releases"][made["tag_name"]]))
else:
    Path(args[args.index("-o") + 1]).write_bytes((hub / "asset").read_bytes())
(hub / "state.json").write_text(json.dumps(said))
'''


@pytest.fixture
def github(tmp_path):
    tree, hub, out = tmp_path / "tree", tmp_path / "hub", tmp_path / "out"
    for folder in (tree / "scripts", tree / "desktop", hub, out):
        folder.mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / "lb-tables-publish.sh", tree / "scripts")
    (out / NAME).write_bytes(b"the tables")
    (tree / "desktop" / "lb_tables.json").write_text(json.dumps({
        "version": VERSION, "sha256": hashlib.sha256(b"the tables").hexdigest(),
        "url": f"https://github.com/the7oker/sautium/releases/download/lb-tables-{VERSION}/{NAME}"}))
    (hub / "curl").write_text(CURL.format(python=sys.executable, hub=str(hub)))
    (hub / "curl").chmod(0o755)

    class GitHub:
        folder = out

        def holds(self, *versions, state="uploaded", **more):
            tags = [f"lb-tables-{v}" for v in versions]
            (hub / "state.json").write_text(json.dumps({
                "releases": {t: {"id": n, "assets": [{"id": n, "name": f"listenbrainz-statistics-tables-{t[10:]}.tar",
                                                      "state": state}]}
                             for n, t in enumerate(tags, 1)}, "tags": tags, **more}))

        def publish(self, *how, token="x"):
            env = {**os.environ, "PATH": f"{hub}:{os.environ['PATH']}", "LB_TABLES_DIR": str(out)}
            env.pop("GITHUB_TOKEN", None)
            if token:
                env["GITHUB_TOKEN"] = token
            return subprocess.run(["bash", str(tree / "scripts" / "lb-tables-publish.sh"), *how], env=env,
                                  capture_output=True, text=True, timeout=30)

        def asked(self):
            return [json.loads(line) for line in (hub / "asked").read_text().splitlines()]

        def state(self):
            return json.loads((hub / "state.json").read_text())
    return GitHub()


OLDER = ("20260901-000002", "20260915-000002", "20261101-000003")


def test_a_package_goes_up_and_the_last_three_stay(github):
    github.holds(*OLDER, "20260815-000002")
    ran = github.publish()
    assert ran.returncode == 0, ran.stderr
    assert "published https://" in ran.stdout and "deleted lb-tables-20260901-000002" in ran.stdout
    kept = [f"lb-tables-{v}" for v in (*OLDER[1:], VERSION)]
    assert sorted(github.state()["tags"]) == sorted(github.state()["releases"]) == kept


def test_one_that_is_up_is_checked_and_never_replaced(github):
    github.holds(*OLDER[1:], VERSION)
    (github.folder.parent / "hub" / "asset").write_bytes(b"the tables")
    before = github.state()
    assert github.publish().returncode == 0
    assert github.state() == before and {method for method, _, _ in github.asked()} == {"GET"}


def test_a_run_from_an_older_tree_never_takes_away_what_it_is_about(github):
    newer = "20270115-000001", "20270201-000001", "20270215-000001"
    github.holds(OLDER[0], VERSION, *newer)
    (github.folder.parent / "hub" / "asset").write_bytes(b"the tables")
    ran = github.publish()
    assert ran.returncode == 0 and "published https://" in ran.stdout, ran.stderr
    assert sorted(github.state()["tags"]) == [f"lb-tables-{v}" for v in (VERSION, *newer)]
    github.holds(*newer)                                    # not there yet: it goes up, and stays
    assert github.publish().returncode == 0
    assert f"lb-tables-{VERSION}" in github.state()["releases"]


def test_an_upload_that_was_cut_is_said_with_what_to_do(github):
    github.holds(VERSION, state="starter")
    before = github.state()
    ran = github.publish()
    assert ran.returncode and "was cut" in ran.stderr and f"releases/edit/lb-tables-{VERSION}" in ran.stderr
    assert github.state() == before


def test_what_came_back_is_not_what_the_tree_pins(github):
    """...and no older one goes for it."""
    github.holds(*OLDER, spoils="another file")
    ran = github.publish()
    assert ran.returncode and "is not the file the tree pins" in ran.stderr
    assert {f"lb-tables-{v}" for v in OLDER} <= set(github.state()["tags"])


def test_github_that_does_not_answer_is_no_empty_one(github):
    github.holds(*OLDER, down=True)
    ran = github.publish()
    assert ran.returncode and "GitHub answers 503" in ran.stderr and len(github.asked()) == 1


def test_a_dry_run_asks_for_no_token_and_changes_nothing(github):
    github.holds(*OLDER)
    before = github.state()
    ran = github.publish("--dry-run", token=None)
    assert ran.returncode == 0, ran.stderr
    assert f"would create release lb-tables-{VERSION}" in ran.stdout
    assert "would delete the release lb-tables-20260901-000002" in ran.stdout
    assert github.state() == before
    assert all(method == "GET" and not signed for method, _, signed in github.asked())


def test_another_file_than_the_pinned_one_goes_nowhere(github):
    github.holds()
    (github.folder / NAME).write_bytes(b"others")
    ran = github.publish()
    assert ran.returncode and "is not the file the tree pins" in ran.stderr
    assert not (github.folder.parent / "hub" / "asked").exists()
