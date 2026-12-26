#!/usr/bin/env python3
"""The suite's runs on GitHub from a checkout (.github/workflows/suite.yml).

    remote.py push REMOTE NAME [COMMIT]     COMMIT (HEAD) as the remote's branch suite/NAME: the push starts a run
    remote.py verdict REMOTE [COMMIT]       what the last run of COMMIT came to

`verdict` looks once and ends 0 for green, 3 for red or cut short, 4 while the run is not over, 5 where there is none;
any other end is a question that got no answer.

No sign-in and no token: git pushes and fetches by the credential it has for the remote. A public repository's runs
answer anybody, 60 questions an hour from one address. Of a private one GitHub says nothing without a sign-in, so its
run leaves the verdict as a note on the commit, refs/notes/suite/<commit>, which git fetches.

A push to a public repository publishes the commit and all it stands on.
"""
import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
API = "https://api.github.com/repos"
WORKFLOW = ".github/workflows/suite.yml"
GREEN, RED, NOT_OVER, NO_RUN = 0, 3, 4, 5


def git(*args, check=True):
    return subprocess.run(["git", "-C", str(REPO), *args], check=check, stdout=subprocess.PIPE, text=True).stdout.strip()


def ask(path):
    """GitHub's answer to nobody in particular; None where it says there is no such thing, as of a private repository."""
    try:
        with urllib.request.urlopen(f"{API}/{path}", timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise SystemExit(f"GitHub answered {e.code}: {e.read().decode(errors='replace')[:300]}") from e


def push(remote, name, commit):
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name) or name.endswith(".lock") or ".." in name:
        raise SystemExit(f"not a name for a branch here: {name!r}")
    new = f"{commit} --not --remotes={remote}"
    found = subprocess.run(["gitleaks", "git", "--config", ".gitleaks.toml", "--no-banner", "--redact",
                            f"--log-opts={new}", "."], cwd=REPO)
    if found.returncode:
        raise SystemExit("gitleaks is not clean over what would be pushed: nothing was")
    subprocess.run(["git", "-C", str(REPO), "push", remote, f"+{commit}:refs/heads/suite/{name}"], check=True)
    print(f"the verdict: python3 scripts/ci/remote.py verdict {remote} {commit}")
    return 0


def of_the_api(repository, commit):
    runs = [r for r in ask(f"{repository}/actions/runs?head_sha={commit}")["workflow_runs"] if r["path"] == WORKFLOW]
    if not runs:
        return NO_RUN, "no run of this commit"
    run = max(runs, key=lambda r: r["run_number"])
    jobs = ask(f"{repository}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
    said = [run["html_url"]]
    if run["status"] != "completed":
        return NOT_OVER, "\n".join([*said, *(f"{j['name']}: {j['conclusion'] or j['status']}" for j in jobs)])
    notes = [note for j in jobs if j["name"] == "verdict"
             for note in ask(f"{repository}/check-runs/{j['id']}/annotations") if note["title"] == "verdict"]
    # The join's own words, else how each job ended: a run cancelled or cut short has none
    said += [note["message"] for note in notes] or [f"{j['name']}: {j['conclusion']}" for j in jobs]
    return GREEN if run["conclusion"] == "success" else RED, "\n".join([*said, f"the run: {run['conclusion']}"])


def of_the_note(remote, commit):
    ref = f"refs/notes/suite/{commit}"
    if not git("ls-remote", remote, ref):
        return NOT_OVER, "no verdict yet: a private repository's run is seen on its page alone until it leaves one"
    git("fetch", "--quiet", remote, f"+{ref}:{ref}")
    said = git("notes", f"--ref={ref}", "show", commit)
    return GREEN if said.startswith("# green") else RED, said


def verdict(remote, commit):
    where = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(\.git)?/?$", git("remote", "get-url", remote))
    if not where:
        raise SystemExit(f"{remote} is no repository of GitHub's")
    code, said = of_the_api(where[1], commit) if ask(where[1]) else of_the_note(remote, commit)
    print(said)
    return code


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("push", "verdict"):
        c = sub.add_parser(name)
        c.add_argument("remote")
        if name == "push":
            c.add_argument("name")
        c.add_argument("commit", nargs="?", default="HEAD")
    a = p.parse_args()
    commit = git("rev-parse", "--verify", f"{a.commit}^{{commit}}")
    return push(a.remote, a.name, commit) if a.command == "push" else verdict(a.remote, commit)


if __name__ == "__main__":
    sys.exit(main())
