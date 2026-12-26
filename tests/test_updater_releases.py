"""The updater takes signed releases only (desktop/updater.py): origin's `v*`
tags, verified against the INSTALLED tree's desktop/release_signers, the
highest version whose commit descends from HEAD; a rewrite is refused, a
version is never taken backwards, a push to main alone reaches nobody. And the
move itself when the tree carries edits: the tree a carrier installed —
`<data dir>/app` — sets them aside as a patch, any other checkout refuses.
Real git repositories in a temp dir, `origin` a bare one, throwaway keys."""

import errno
import http.server
import os
import subprocess
import sys
import threading
import types
import urllib.request
from pathlib import Path

import psutil
import pytest

from desktop import release_verify, updater
from desktop.config_manager import get_data_dir
from desktop.utils import get_project_root
from tests.release_signing import Key, push_signed_tag


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check,
                          capture_output=True, text=True).stdout.strip()


class World:
    def __init__(self, tmp_path, monkeypatch, key):
        self.tmp, self.monkeypatch, self.key = tmp_path, monkeypatch, key
        self.origin = tmp_path / "origin.git"
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.origin, "config", "uploadpack.allowFilter", "true")    # as GitHub does
        self.seed = tmp_path / "seed"
        git(tmp_path, "clone", "-q", str(self.origin), str(self.seed))
        self.base = self.commit("v1\n", signers=[key])
        self.managed = get_data_dir() / "app"
        self.working = tmp_path / "work" / "djai"
        for tree in (self.managed, self.working):
            git(tmp_path, "clone", "-q", "-b", "main", str(self.origin), str(tree))

    def commit(self, app: str, signers=None, version: str = None) -> str:
        (self.seed / "app.txt").write_text(app)
        paths = ["app.txt"]
        if version:
            (self.seed / "desktop").mkdir(exist_ok=True)
            (self.seed / "desktop" / "build_common.py").write_text(f'VERSION = "{version}"\n')
            paths.append("desktop/build_common.py")
        if signers is not None:
            (self.seed / "desktop").mkdir(exist_ok=True)
            (self.seed / "desktop" / "release_signers").write_text(
                "".join(k.line(f"key{i}") + "\n" for i, k in enumerate(signers)))
            paths.append("desktop/release_signers")
        git(self.seed, "add", *paths)
        git(self.seed, "commit", "-qm", app.strip())
        git(self.seed, "push", "-q", "-f", "origin", "HEAD:main")
        return git(self.seed, "rev-parse", "HEAD")

    def tag(self, name: str, commit: str, key: Key = None, **kw) -> None:
        push_signed_tag(self.seed, key or self.key, commit, name, **kw)
        git(self.seed, "push", "-q", "-f", "origin", f"refs/tags/{name}")

    def lightweight(self, name: str, commit: str) -> None:
        git(self.seed, "tag", "-f", name, commit)
        git(self.seed, "push", "-q", "-f", "origin", f"refs/tags/{name}")

    def use(self, tree):
        self.monkeypatch.setattr("desktop.utils.get_project_root", lambda: tree)

    def check(self, tree=None) -> updater.Survey:
        self.use(tree or self.managed)
        return updater.check_for_updates()

    def update(self, tree=None):
        self.use(tree or self.managed)
        return updater.reset_to_release()

    def head(self, tree=None) -> str:
        return git(tree or self.managed, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path, monkeypatch):
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "data"))
    return World(tmp_path, monkeypatch, Key(sk=True))


# ── what is offered ───────────────────────────────────────────────────────

def test_a_push_to_main_alone_reaches_nobody(world):
    world.commit("v2\n")
    survey = world.check()
    assert (survey.installed, survey.offered, survey.rewrite, survey.refused) == (None, None, None, [])
    old, release, error, _ = world.update()
    assert (release, error) == (None, "no signed release descends from this checkout")
    assert world.head() == world.base


def test_a_normal_release_is_offered_and_taken(world):
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    survey = world.check()
    assert survey.offered == updater.Release("v0.2.0", (0, 2, 0), tip)
    assert survey.offered.label == "Sautium 0.2.0"
    old, release, error, set_aside = world.update()
    assert (old, release.name, error, set_aside) == (world.base, "v0.2.0", None, None)
    assert world.head() == tip
    assert (world.managed / "app.txt").read_text() == "v2\n"
    after = world.check()
    assert (after.installed.name, after.offered) == ("v0.2.0", None)


def test_the_move_goes_to_the_verified_commit_not_to_main(world):
    tagged = world.commit("v2\n")
    world.tag("v0.2.0", tagged)
    world.commit("v3, unreleased\n")
    world.update()
    assert world.head() == tagged


def test_two_releases_at_once_offer_the_highest(world):
    first = world.commit("v2\n")
    world.tag("v0.2.0", first)
    second = world.commit("v3\n")
    world.tag("v0.3.0", second)
    assert world.check().offered.name == "v0.3.0"
    world.update()
    assert world.head() == second


def test_versions_compare_as_numbers(world):
    nine = world.commit("v2\n")
    world.tag("v0.9.0", nine)
    ten = world.commit("v3\n")
    world.tag("v0.10.0", ten)
    assert world.check().offered.name == "v0.10.0"


def test_a_version_is_never_taken_backwards(world):
    tip = world.commit("v2\n", version="0.3.0")
    world.tag("v0.3.0", tip)
    world.update()
    later = world.commit("v3\n")
    world.tag("v0.2.5", later)            # descends from HEAD, a lower version
    survey = world.check()
    assert (survey.installed.name, survey.offered) == ("v0.3.0", None)


def test_a_checkout_ahead_of_the_newest_release_has_it_installed(world):
    tagged = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tagged)
    world.commit("v3\n")
    tree = world.working
    git(tree, "pull", "-q", "--ff-only", "origin", "main")
    survey = world.check(tree)
    assert (survey.installed.name, survey.offered, survey.rewrite) == ("v0.2.0", None, None)


def test_the_unsigned_tags_before_the_floor_are_never_releases(world):
    world.lightweight("v0.1.0", world.base)
    world.lightweight("v0.1.1", world.base)
    survey = world.check()
    assert (survey.installed, survey.offered, survey.refused) == (None, None, [])


# ── rotation ──────────────────────────────────────────────────────────────

def test_a_release_that_rotates_the_list_governs_the_next(world):
    new_key = Key()
    rotating = world.commit("v2\n", signers=[new_key])
    world.tag("v0.2.0", rotating)                       # signed by the old key
    nxt = world.commit("v3\n")
    world.tag("v0.3.0", nxt, key=new_key)               # by the new key only

    survey = world.check()
    assert survey.offered.name == "v0.2.0"              # v0.3.0 is not yet trusted here
    assert survey.refused == []                         # but it is the chain's next step, no refusal

    world.update()
    assert world.check().offered.name == "v0.3.0"
    world.update()
    assert world.head() == nxt


def test_a_rotated_out_keys_later_tag_is_refused(world):
    new_key = Key()
    rotating = world.commit("v2\n", signers=[new_key])
    world.tag("v0.2.0", rotating)
    world.update()
    later = world.commit("v3\n")
    world.tag("v0.3.0", later)                           # the old key, no longer listed
    survey = world.check()
    assert survey.offered is None
    assert survey.refused[0][0] == "v0.3.0" and "not listed" in survey.refused[0][1]


def test_the_list_is_read_from_head_not_the_working_copy(world):
    stranger = Key()
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip, key=stranger)
    (world.managed / "desktop" / "release_signers").write_text(stranger.line() + "\n")
    survey = world.check()
    assert survey.offered is None and survey.refused[0][0] == "v0.2.0"


def test_the_list_is_read_from_head_not_the_fetched_tree(world):
    stranger = Key()
    tip = world.commit("v2\n", signers=[stranger])       # the release adds its own key
    world.tag("v0.2.0", tip, key=stranger)
    assert world.check().offered is None


def test_an_empty_installed_list_takes_nothing(world):
    tip = world.commit("v2\n", signers=[])
    world.tag("v0.2.0", tip)
    world.update()                                       # signed by the old list
    later = world.commit("v3\n")
    world.tag("v0.3.0", later)
    assert world.check().offered is None


# ── the chain: a rotation revokes for every launcher ──────────────────────

def off_main(world, parent: str, app: str, signers=None) -> str:
    """A commit on `parent` that main never carries — pushed as a tag only;
    `signers` replaces the list its tree carries."""
    tree = git(world.seed, "rev-parse", f"{parent}^{{tree}}")
    index = world.tmp / "side-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    subprocess.run(["git", "read-tree", tree], cwd=world.seed, env=env, check=True)
    files = {"app.txt": app}
    if signers is not None:
        files["desktop/release_signers"] = "".join(k.line(f"key{i}") + "\n" for i, k in enumerate(signers))
    for path, text in files.items():
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=world.seed, input=text, check=True,
                              capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"], cwd=world.seed,
                       env=env, check=True)
    side = subprocess.run(["git", "write-tree"], cwd=world.seed, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()
    index.unlink()
    return git(world.seed, "commit-tree", side, "-p", parent, "-m", app.strip())


@pytest.fixture
def rotated(world):
    """r0 = v0.2.0 lists {A, R} and is installed; r1 = v0.3.0 rotates the
    list to {B, R}, signed by R: A is the stolen key."""
    a, r, b = world.key, Key(), Key()
    r0 = world.commit("r0\n", signers=[a, r], version="0.2.0")
    world.tag("v0.2.0", r0)
    world.update()
    r1 = world.commit("r1\n", signers=[b, r], version="0.3.0")
    world.tag("v0.3.0", r1, key=r)
    return world, a, r, b, r0, r1


def test_a_stolen_keys_tag_on_the_installed_commit_hides_no_rotation(rotated):
    """Review round 1's H1: the thief signs v0.9.0 with A on r0 itself. HEAD
    contains it and the installed list verifies it, but r0's tree states
    0.2.0, so it is no installed release: the walk still sees the rotation."""
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.9.0", r0, key=a)
    survey = world.check()
    assert (survey.installed.name, survey.held, survey.offered.name) == ("v0.2.0", "v0.9.0", "v0.3.0")
    evil = off_main(world, r0, "thief\n")
    world.tag("v0.9.1", evil, key=a)
    survey = world.check()
    assert survey.offered is None and survey.fork == ("v0.9.1", "v0.3.0")
    world.update()
    assert world.head() == r0


def test_a_stolen_keys_tag_on_a_commit_that_once_stated_a_higher_version_hides_no_rotation(world):
    """Review round 2: a merged commit below r0 said VERSION = "9.0.0"; the
    thief's v9.0.0 there states its own version, but no release HEAD holds
    is above what HEAD itself states."""
    a, r, b = world.key, Key(), Key()
    planted = world.commit("a merged bump\n", signers=[a, r], version="9.0.0")
    r0 = world.commit("r0\n", version="0.2.0")
    world.tag("v0.2.0", r0)
    world.update()
    world.tag("v0.3.0", world.commit("r1\n", signers=[b, r], version="0.3.0"), key=r)
    world.tag("v9.0.0", planted, key=a)
    world.tag("v9.0.1", off_main(world, r0, "thief\n"), key=a)
    survey = world.check()
    assert (survey.installed.name, survey.held, survey.offered) == ("v0.2.0", "v9.0.0", None)
    assert survey.fork == ("v9.0.1", "v0.3.0")
    world.update()
    assert world.head() == r0


def test_a_stolen_keys_tag_just_above_the_installed_version_hides_no_rotation(world):
    a, r, b = world.key, Key(), Key()
    planted = world.commit("a merged bump\n", signers=[a, r], version="0.2.1")
    r0 = world.commit("r0\n", version="0.2.0")
    world.tag("v0.2.0", r0)
    world.update()
    world.tag("v0.3.0", world.commit("r1\n", signers=[b, r], version="0.3.0"), key=r)
    world.tag("v0.2.1", planted, key=a)
    world.tag("v0.2.2", off_main(world, r0, "thief\n"), key=a)
    survey = world.check()
    assert (survey.installed.name, survey.held, survey.offered) == ("v0.2.0", "v0.2.1", None)


def test_a_working_tree_stating_no_version_still_never_goes_backwards(world):
    """Review round 3: a HEAD whose VERSION line is its own edit sets no
    ceiling, so the release it holds still ends the read."""
    tagged = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tagged)
    world.commit("dev\n", version="0.3.0.dev0")
    git(world.working, "pull", "-q", "--ff-only", "origin", "main")
    world.tag("v0.1.9", world.commit("later\n"))
    survey = world.check(world.working)
    assert (survey.installed.name, survey.offered, survey.rewrite) == ("v0.2.0", None, None)


def test_a_lower_name_on_a_commit_stating_a_higher_version_is_no_installed_release(world):
    tip = world.commit("v2\n", version="0.3.0")
    world.tag("v0.2.0", tip)
    world.update()
    survey = world.check()
    assert (survey.installed, survey.held) == (None, "v0.2.0")


def test_a_working_tree_ahead_with_its_version_bumped_keeps_its_installed_release(world):
    tagged = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tagged)
    world.commit("bump\n", version="0.3.0")                # not released yet
    git(world.working, "pull", "-q", "--ff-only", "origin", "main")
    assert world.check(world.working).installed.name == "v0.2.0"


def test_a_fork_below_a_rewrite_is_not_said(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.4.0", off_main(world, r0, "thief\n"), key=a)
    git(world.seed, "checkout", "-q", "--orphan", "rewritten")
    world.tag("v0.5.0", world.commit("rewritten\n", signers=[a, r], version="0.5.0"), key=r)
    survey = world.check()
    assert (survey.offered, survey.rewrite.name, survey.fork) == (None, "v0.5.0", None)
    assert not any(name == "v0.4.0" for name, _ in survey.refused)


def test_nested_forks_cut_at_the_lower_link(rotated):
    """The thief's v0.2.5 on r0 (A; its tree lists A and T), v0.2.6 on it (T),
    v0.2.7 beside v0.2.6 (A): forks at v0.2.5 and, with the owner's v0.3.0, at
    r0 — the walk stops at r0, never offering v0.2.5."""
    world, a, r, b, r0, r1 = rotated
    t = Key()
    base = off_main(world, r0, "thief base\n", signers=[a, t])
    world.tag("v0.2.5", base, key=a)
    world.tag("v0.2.6", off_main(world, base, "thief 6\n"), key=t)
    world.tag("v0.2.7", off_main(world, base, "thief 7\n"), key=a)
    survey = world.check()
    assert survey.offered is None and survey.fork == ("v0.3.0", "v0.2.5")


def test_a_lightweight_tag_above_a_fork_hides_no_fork_sentence(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.4.0", off_main(world, r0, "thief\n"), key=a)
    world.lightweight("v9.9.9", r1)
    survey = world.check()
    assert survey.refused[0][0] == "v9.9.9" and survey.fork == ("v0.4.0", "v0.3.0")
    assert "Releases v0.4.0 and v0.3.0" in updater.survey_words(survey)[1][-1]


def test_the_fork_sentence_is_never_beside_an_offer():
    offered = updater.Release("v0.2.0", (0, 2, 0), "0" * 40)
    heading, lines = updater.survey_words(updater.Survey(offered=offered, refused=[("v0.4.0", "x")],
                                                         fork=("v0.4.0", "v0.3.0")))
    assert not any("v0.4.0" in line for line in lines)


# ── launchers and scripts/release.py judge one origin alike ──────────────

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release.py"


def _maintainer(world, floor: str):
    """The owner's checkout of the same origin, its floor recorded as `tag`
    records it."""
    repo = world.tmp / "maint"
    if not repo.exists():
        git(world.tmp, "clone", "-q", str(world.origin), str(repo))
    git(repo, "fetch", "-q", "origin", f"refs/tags/{floor}:refs/tags/{floor}")
    git(repo, "config", "sautium.releaseFloor", git(repo, "rev-parse", f"refs/tags/{floor}"))
    return lambda *args: subprocess.run([sys.executable, str(SCRIPT), *args, "--repo", str(repo)],
                                        capture_output=True, text=True)


def test_release_py_refuses_what_the_launcher_refuses_on_the_installed_commit(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.9.0", r0, key=a)
    world.tag("v0.9.1", off_main(world, r0, "thief\n"), key=a)
    script = _maintainer(world, "v0.2.0")
    assert world.check().offered is None
    assert script("verify", "0.9.1").returncode != 0 and script("verify", "0.9.0").returncode != 0


def test_release_py_refuses_a_link_below_a_fork(rotated):
    """Below the cut a thief's lower version is a link of the walk, never a
    release of the chain."""
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.2.5", off_main(world, r0, "thief\n"), key=a)
    script = _maintainer(world, "v0.2.0")
    assert script("verify", "0.2.5").returncode != 0
    assert script("verify", "0.3.0").returncode != 0
    assert world.check().offered is None


def test_a_tag_object_too_large_is_refused_by_both(world):
    """Review round 1's M1: the launcher never reads a tag object over 64 KiB;
    release.py must not take it into the chain either."""
    world.tag("v0.2.0", world.commit("r1\n", version="0.2.0"))
    r2 = world.commit("r2\n", version="0.3.0")
    payload = (f"object {r2}\ntype commit\ntag v0.3.0\ntagger T <t@t> 1794470000 +0000\n\n"
               + "x" * 70000 + "\n").encode()
    oid = subprocess.run(["git", "hash-object", "-t", "tag", "-w", "--stdin"], cwd=world.seed,
                         input=payload + world.key.sign(payload), capture_output=True, check=True).stdout.decode().strip()
    git(world.seed, "update-ref", "refs/tags/v0.3.0", oid)
    git(world.seed, "push", "-q", "-f", "origin", "refs/tags/v0.3.0")
    assert world.check().refused[0] == ("v0.3.0", "a tag too large to be a release tag")
    verdict = _maintainer(world, "v0.2.0")("verify", "0.3.0")
    assert verdict.returncode != 0 and "too large" in verdict.stdout


def test_a_stolen_keys_tag_on_top_of_a_rotation_is_refused_below_it(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.4.0", world.commit("thief\n"), key=a)      # on r1; A is in the installed list
    survey = world.check()
    assert survey.offered == updater.Release("v0.3.0", (0, 3, 0), r1)
    assert survey.refused[0][0] == "v0.4.0" and "not listed" in survey.refused[0][1]
    world.update()
    assert world.head() == r1
    assert world.check().offered is None


def test_a_stolen_keys_tag_beside_a_rotation_is_a_fork_and_nothing_above_r0_is_taken(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.4.0", off_main(world, r0, "thief\n"), key=a)
    survey = world.check()
    assert survey.offered is None
    assert survey.refused[0][0] == "v0.4.0" and "does not descend from v0.3.0" in survey.refused[0][1]
    assert survey.fork == ("v0.4.0", "v0.3.0")
    assert "Releases v0.4.0 and v0.3.0 continue the same release" in updater.survey_words(survey)[1][-1]
    old, release, error, _ = world.update()
    assert release is None and world.head() == r0
    git(world.seed, "push", "-q", "origin", ":refs/tags/v0.4.0")      # the owner deletes it
    assert world.check().offered.name == "v0.3.0"


def test_a_stolen_keys_lower_version_beside_a_rotation_takes_nothing_either(rotated):
    """The walk goes up by version, and a thief picks any version: one
    below the rotation, on r0, would come first and make the owner's r1 the
    fork. Two signed continuations of one release take neither, whatever
    their versions."""
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.2.5", off_main(world, r0, "thief\n"), key=a)
    survey = world.check()
    assert survey.offered is None
    assert survey.fork == ("v0.3.0", "v0.2.5")


def test_a_launcher_below_a_rotation_takes_it_then_the_new_keys_release(rotated):
    world, a, r, b, r0, r1 = rotated
    r2 = world.commit("r2\n")
    world.tag("v0.4.0", r2, key=b)
    survey = world.check()
    assert (survey.offered.name, survey.refused) == ("v0.3.0", [])
    world.update()
    assert world.check().offered.name == "v0.4.0"
    world.update()
    assert world.head() == r2


def test_two_rotations_are_walked_in_one_check(rotated):
    world, a, r, b, r0, r1 = rotated
    c = Key()
    r2 = world.commit("r2\n", signers=[c, r])
    world.tag("v0.4.0", r2, key=r)
    r3 = world.commit("r3\n")
    world.tag("v0.5.0", r3, key=c)
    world.tag("v0.6.0", world.commit("thief a\n"), key=a)      # rotated out at r1
    world.tag("v0.7.0", world.commit("thief b\n"), key=b)      # rotated out at r2
    survey = world.check()
    assert survey.offered.name == "v0.4.0"                        # both rotations at once: R signed them
    assert [name for name, _ in survey.refused] == ["v0.7.0", "v0.6.0"]
    world.update()
    assert world.check().offered.name == "v0.5.0"
    world.update()
    assert (world.head(), world.check().offered) == (r3, None)


def test_a_key_the_installed_list_holds_is_refused_where_its_predecessor_dropped_it(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.4.0", world.commit("r2\n"), key=b)            # B: not in the installed list
    world.tag("v0.5.0", world.commit("t\n"), key=a)             # A: in it, not in r2's
    survey = world.check()
    assert survey.offered.name == "v0.3.0"
    assert survey.refused == [("v0.5.0", survey.refused[0][1])] and "not listed" in survey.refused[0][1]


def test_a_first_install_walks_the_chain_from_the_installers_release(world, monkeypatch):
    a, r, b = world.key, Key(), Key()
    r0 = world.commit("r0\n", signers=[a, r], version="0.2.0")
    world.tag("v0.2.0", r0)
    r1 = world.commit("r1\n", signers=[b, r], version="0.3.0")
    world.tag("v0.3.0", r1, key=r)
    world.tag("v0.9.0", off_main(world, r1, "thief\n"), key=a)  # the payload's list holds A
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 2, 0))
    app, _ = _fresh(world, "app")
    assert updater.install_release(str(app), _payload_list(world, a, r)).name == "v0.3.0"
    assert git(app, "rev-parse", "HEAD") == r1
    r2 = world.commit("r2\n", version="0.4.0")
    world.tag("v0.4.0", r2, key=b)
    assert world.check(app).offered.name == "v0.4.0"


def test_a_first_install_never_starts_below_the_installers_release(world, monkeypatch):
    a, r = world.key, Key()
    world.tag("v0.2.0", world.commit("r0\n", signers=[a, r], version="0.2.0"))
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    app, _ = _fresh(world, "app")
    assert updater.install_release(str(app), _payload_list(world, a, r)) is None


def test_a_new_root_is_no_update_for_the_old_chain_and_its_installer_moves_on(world, monkeypatch):
    """Both keys lost: a release signed by new keys starts a new chain. An
    installed launcher stays where it is; an installer built at the new root
    — a first install or one over the old clone — follows the new chain."""
    a, r = world.key, Key()
    r0 = world.commit("r0\n", signers=[a, r], version="0.2.0")
    world.tag("v0.2.0", r0)
    world.update()
    n, r2 = Key(sk=True), Key()
    world.tag("v0.3.0", world.commit("new root\n", signers=[n, r2], version="0.3.0"), key=n)
    n1 = world.commit("n1\n", version="0.4.0")
    world.tag("v0.4.0", n1, key=n)
    survey = world.check()
    assert (survey.installed.name, survey.offered, survey.rewrite) == ("v0.2.0", None, None)
    assert [name for name, _ in survey.refused] == ["v0.4.0", "v0.3.0"]
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    app, _ = _fresh(world, "app")
    assert updater.install_release(str(app), _payload_list(world, n, r2)).name == "v0.4.0"
    assert updater.install_release(str(world.managed), _payload_list(world, n, r2)).name == "v0.4.0"
    assert world.head() == n1
    world.tag("v0.5.0", world.commit("n2\n", version="0.5.0"), key=n)
    assert world.check().offered.name == "v0.5.0"


# ── what is refused ───────────────────────────────────────────────────────

def test_a_signed_release_that_rewrites_history_is_refused(world):
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    world.update()
    git(world.seed, "reset", "-q", "--hard", world.base)
    rewritten = world.commit("v2, rewritten\n")
    world.tag("v0.3.0", rewritten)
    survey = world.check()
    assert (survey.installed.name, survey.offered, survey.rewrite.name) == ("v0.2.0", None, "v0.3.0")
    old, release, error, _ = world.update()
    assert release is None and error
    assert world.head() == tip


def orphan(world):
    """A history that shares nothing with HEAD's, as a rewrite leaves it."""
    git(world.seed, "checkout", "-q", "--orphan", "other")
    (world.seed / "app.txt").write_text("elsewhere\n")
    git(world.seed, "commit", "-qam", "elsewhere")


def test_a_rewrite_below_a_release_that_descends_is_not_reported(world):
    orphan(world)
    world.tag("v0.2.0", git(world.seed, "rev-parse", "HEAD"))
    git(world.seed, "checkout", "-q", "main")
    good = world.commit("v2\n")
    world.tag("v0.3.0", good)
    survey = world.check()
    assert (survey.offered.name, survey.rewrite) == ("v0.3.0", None)


def test_a_rewrite_above_a_release_that_descends_is_said_beside_it(world):
    good = world.commit("v2\n")
    world.tag("v0.2.0", good)
    orphan(world)
    world.tag("v0.3.0", git(world.seed, "rev-parse", "HEAD"))
    git(world.seed, "checkout", "-q", "main")
    survey = world.check()
    assert (survey.offered.name, survey.rewrite.name) == ("v0.2.0", "v0.3.0")


def test_a_lightweight_tag_is_refused(world):
    tip = world.commit("v2\n")
    world.lightweight("v0.2.0", tip)
    survey = world.check()
    assert survey.offered is None
    assert survey.refused == [("v0.2.0", "a lightweight tag, not a signed release")]


def test_a_renamed_tag_is_refused(world):
    tip = world.commit("v2\n")
    world.tag("v9.9.9", tip, header_name="v0.2.0")       # the signed v0.2.0 pushed as v9.9.9
    survey = world.check()
    assert survey.offered is None
    assert survey.refused[0][0] == "v9.9.9" and "named 'v0.2.0'" in survey.refused[0][1]


def test_a_moved_tag_is_judged_as_it_is_now(world):
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip)
    assert world.check().offered.commit == tip
    elsewhere = world.commit("v3\n")
    world.tag("v0.2.0", elsewhere, key=Key())            # moved, re-signed by a stranger
    survey = world.check()
    assert survey.offered is None and survey.refused[0][0] == "v0.2.0"
    world.lightweight("v0.2.0", elsewhere)               # moved again, unsigned
    assert world.check().refused == [("v0.2.0", "a lightweight tag, not a signed release")]


def test_a_tag_moved_backwards_is_judged_as_it_is_now(world):
    first = world.commit("v2\n")
    later = world.commit("v3\n")
    world.tag("v0.3.0", later)
    assert world.check().offered.commit == later
    world.tag("v0.3.0", first)                           # re-signed, on an older commit: no fast-forward
    assert world.check().offered.commit == first


def test_names_that_are_no_release_never_reach_a_fetch(world):
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip)
    for junk in ("vИ", "v1.2", "v01.2.3", "v1.2.3-rc1"):
        world.lightweight(junk, tip)
    raw = subprocess.run(["git", "tag", b"v\xff".decode("latin-1")], cwd=world.seed)    # not UTF-8 on the wire
    assert raw.returncode == 0
    subprocess.run(["git", "push", "-q", "origin", "--tags"], cwd=world.seed, check=True)
    survey = world.check()
    assert (survey.offered.name, survey.refused) == ("v0.2.0", [])
    assert git(world.managed, "for-each-ref", "--format=%(refname)", updater.RELEASE_REFS) == \
        f"{updater.RELEASE_REFS}v0.2.0"


def _has(repo, oid) -> bool:
    return subprocess.run(["git", "cat-file", "-e", oid], cwd=repo).returncode == 0


def test_a_tag_that_does_not_verify_costs_no_more_than_its_tag_object(world):
    git(world.seed, "checkout", "-q", "--orphan", "junk")
    (world.seed / "big.bin").write_bytes(os.urandom(2_000_000))
    git(world.seed, "add", "big.bin")
    git(world.seed, "commit", "-qm", "junk")
    junk = git(world.seed, "rev-parse", "HEAD")
    blob = git(world.seed, "rev-parse", "HEAD:big.bin")
    world.tag("v9.0.0", junk, key=Key())                 # a stranger's signature over a big history
    git(world.seed, "checkout", "-q", "main")
    survey = world.check()
    assert survey.refused[0][0] == "v9.0.0"
    assert not _has(world.managed, blob) and not _has(world.managed, junk)
    # The probe is a partial clone: asking it for the blob would fetch it, so
    # its size answers instead.
    probe = Path(git(world.managed, "rev-parse", "--absolute-git-dir")) / updater.PROBE_DIR
    assert sum(f.stat().st_size for f in (probe / "objects").rglob("*") if f.is_file()) < 50_000


def test_a_tag_over_a_long_history_costs_only_its_tip(world):
    lines = []
    for i in range(1, 2001):
        lines += ["commit refs/heads/long", f"committer t <t@t> {1700000000 + i} +0000",
                  f"data {len(str(i))}", str(i), ""]        # each continues the branch it is on
    subprocess.run(["git", "fast-import", "--quiet"], cwd=world.seed, check=True,
                   input="\n".join(lines).encode())
    world.tag("v9.0.0", git(world.seed, "rev-parse", "refs/heads/long"), key=Key())
    assert world.check().refused[0][0] == "v9.0.0"
    probe = Path(git(world.managed, "rev-parse", "--absolute-git-dir")) / updater.PROBE_DIR
    assert sum(f.stat().st_size for f in (probe / "objects").rglob("*") if f.is_file()) < 20_000


def test_a_probe_that_is_no_repository_is_made_again_never_falls_through(world):
    git_dir = Path(git(world.managed, "rev-parse", "--absolute-git-dir"))
    probe = git_dir / updater.PROBE_DIR
    probe.mkdir()
    (probe / "HEAD").write_text("ref: refs/heads/main\n")        # an init that died after HEAD
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip)
    assert world.check().offered.name == "v0.2.0"
    assert not (git_dir / "shallow").exists()
    assert git(world.managed, "config", "--get", "extensions.partialClone", check=False) == ""


def test_a_git_that_hangs_is_no_survey(world, monkeypatch):
    hanging = world.tmp / "hanging-git"
    hanging.write_text('#!/bin/sh\ncase "$*" in *ls-remote*) sleep 60;; esac\nexec git "$@"\n')
    hanging.chmod(0o755)
    monkeypatch.setattr(updater, "_git", lambda: str(hanging))
    real = updater._git_bytes
    monkeypatch.setattr(updater, "_git_bytes", lambda args, cwd=None, stdin=b"", timeout=60, **kw: real(
        args, cwd, stdin, 1 if "ls-remote" in args else timeout, **kw))
    assert world.check() is None
    # what it ran ended with it
    assert not [p for p in psutil.process_iter(["cmdline"]) if str(hanging) in (p.info["cmdline"] or [])]


@pytest.fixture
def behind_a_proxy(world, monkeypatch):
    """The managed tree's origin on the web, and settings of the system that
    name a proxy which takes no git; what each was asked. `stalls`: it takes
    git, and the answer to a fetch never comes."""
    asked, ended = {"origin": 0, "proxy": 0, "stalls": False}, threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def _any(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.startswith("http://"):
                asked["proxy"] += 1
                if not asked["stalls"]:
                    self.send_error(403)
                    return
                if b"command=fetch" in body:
                    ended.wait(120)
                    return
                self.path = "/" + self.path.split("/", 3)[3]
            else:
                asked["origin"] += 1
            path, _, query = self.path.partition("?")
            told = {"GIT_PROJECT_ROOT": str(world.tmp), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path,
                    "QUERY_STRING": query, "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                    "GIT_PROTOCOL": self.headers.get("Git-Protocol", "")}
            said = subprocess.run(["git", "http-backend"], input=body, env={**os.environ, **told},
                                  capture_output=True).stdout
            head, _, content = said.partition(b"\r\n\r\n")
            headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n"))
            self.send_response(int(headers.pop("Status", "200").split()[0]))
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = _any

        def log_message(self, *args):
            pass

    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    here = f"http://127.0.0.1:{web.server_address[1]}"
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": here})
    monkeypatch.setattr(updater.proxies, "near", lambda host: False)
    monkeypatch.setattr(updater, "_answered", None)
    git(world.managed, "remote", "set-url", "origin", f"{here}/origin.git")
    yield asked
    ended.set()
    web.shutdown()
    web.server_close()


def test_updates_arrive_past_a_proxy_that_takes_no_git(world, behind_a_proxy, caplog):
    """git never read the system's settings, so where their proxy refuses it
    a launcher before 0.3.22 updated all the same."""
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    assert world.check().offered.name == "v0.2.0"
    assert behind_a_proxy["proxy"] == 1             # gone round once, not at each question
    assert updater.perform_update(Services(), {})[0] is True and world.head() == tip
    git(world.managed, "remote", "set-url", "origin", git(world.managed, "remote", "get-url", "origin") + ".gone")
    updater._answered = None
    assert world.check() is None
    assert "403" in caplog.records[-1].getMessage()         # the first road's word, not the second's 404


def test_updates_arrive_past_a_proxy_that_answers_and_then_says_nothing(world, behind_a_proxy, monkeypatch):
    """It answered what releases there are and stalled on the first of them:
    the check held the tree for the fetch's half hour, and no road but this
    was tried."""
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    behind_a_proxy["stalls"] = True
    monkeypatch.setattr(updater, "_STALLED_SECONDS", 2)
    found = []
    look = threading.Thread(target=lambda: found.append(world.check()), daemon=True)
    look.start()
    look.join(60)
    assert found and found[0].offered.name == "v0.2.0" and behind_a_proxy["origin"]


def test_the_two_roads_to_origin_share_one_wait(monkeypatch):
    clock, waits = [0.0], []

    def hangs(args, cwd, stdin, timeout, flushed, road):
        clock[0] += timeout
        waits.append((road, timeout))
        raise updater.UpdateError(f"no answer by {road}")
    monkeypatch.setattr(updater, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(updater, "_origin", lambda cwd: "https://origin")
    monkeypatch.setattr(updater.proxies, "for_child", lambda url: [{"https_proxy": "p"}, {}])
    monkeypatch.setattr(updater, "_git_bytes", hangs)
    monkeypatch.setattr(updater, "_answered", None)
    for how, taken in (({"timeout": 120, "patience": 60}, [({"https_proxy": "p"}, 60), ({}, 60)]),
                       ({"timeout": 1800}, [({"https_proxy": "p"}, 1800)])):
        waits.clear()
        with pytest.raises(updater.UpdateError, match="by {'https_proxy'"):
            updater._ask_origin([], None, **how)
        assert waits == taken


def test_a_check_with_no_room_says_so(world, monkeypatch):
    """It told the person to look to the internet connection (until 2026-12-26)."""
    world.tag("v0.2.0", world.commit("v2\n"))
    real = updater._git_bytes

    def no_room(args, *rest, **how):
        if "fetch" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: write error: No space left on device\n")
        return real(args, *rest, **how)
    monkeypatch.setattr(updater, "_git_bytes", no_room)
    with pytest.raises(updater.DiskFull) as said:
        world.check()
    assert str(said.value) == updater.DISK_FULL


def test_an_origin_at_a_former_address_is_moved_before_the_check(world, monkeypatch, tmp_path):
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip)
    former = tmp_path / "former-address.git"
    git(world.managed, "remote", "set-url", "origin", str(former))
    monkeypatch.setattr(updater, "ORIGIN_MOVES", {"former-address": str(world.origin)})
    assert world.check().offered.name == "v0.2.0"
    assert git(world.managed, "remote", "get-url", "origin") == str(world.origin)


def test_a_release_that_verifies_is_fetched_with_its_history(world):
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip)
    world.check()
    assert _has(world.managed, f"{tip}^{{tree}}")


def test_the_installed_release_keeps_its_name(world, monkeypatch):
    """The next check dropped it, and every launcher's node said a commit
    where its version belongs (until 2026-12-26)."""
    old = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", old)
    world.update()
    world.tag("v0.3.0", world.commit("v3\n", version="0.3.0"))
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 2, 0))        # what the running tree states
    for _ in range(2):
        assert world.check().offered.name == "v0.3.0"
        assert updater.head_release(world.managed) == "v0.2.0"
    world.update()
    world.check()
    assert git(world.managed, "for-each-ref", "--format=%(refname)", updater.RELEASE_REFS) == \
        f"{updater.RELEASE_REFS}v0.3.0"


def test_a_deleted_tag_leaves_with_its_release(world):
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip)
    assert world.check().offered
    git(world.seed, "push", "-q", "origin", ":refs/tags/v0.2.0")
    assert world.check().offered is None
    assert git(world.managed, "for-each-ref", updater.RELEASE_REFS) == ""


def test_a_tag_moved_upstream_never_fails_the_fetch(world):
    tip = world.commit("v2\n")
    world.lightweight("v0.2.0", tip)
    git(world.managed, "fetch", "-q", "--tags", "origin")   # refs/tags/v0.2.0 here, as a person's fetch leaves it
    world.tag("v0.2.0", tip)                                # replaced upstream by the signed one
    assert world.check().offered.name == "v0.2.0"


def test_refused_tags_below_the_installed_release_are_not_judged(world):
    world.lightweight("v0.1.5", world.base)
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    world.update()
    assert world.check().refused == []


def test_no_signed_tag_at_all_offers_nothing(world):
    tip = world.commit("v2\n")
    world.lightweight("v0.2.0", tip)
    world.lightweight("latest", tip)
    survey = world.check()
    assert (survey.installed, survey.offered, survey.rewrite) == (None, None, None)


def test_an_unreachable_origin_is_no_survey(world, tmp_path):
    git(world.managed, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert world.check() is None
    old, release, error, _ = world.update()
    assert release is None and "ls-remote" in error


def test_an_update_that_breaks_after_the_stop_brings_the_services_back(world, monkeypatch):
    calls = []

    class Services:
        def stop_backend(self): calls.append("stop_backend")
        def start_backend(self, cb=None): calls.append("start_backend"); return True

    def broken():
        raise UnicodeDecodeError("cp1252", b"\x81", 0, 1, "undefined")
    monkeypatch.setattr(updater, "reset_to_release", broken)
    monkeypatch.setattr(updater, "_update_failed", lambda config, step, error: calls.append(("failed", step)))
    assert updater.perform_update(Services(), {}) == (False, [], False, True)
    assert calls == ["stop_backend", ("failed", "checkout"), "start_backend"]


def test_git_output_is_read_as_utf8_whatever_the_locale(world, monkeypatch):
    world.commit("v2 — ünïcode\n")
    monkeypatch.setattr("locale.getpreferredencoding", lambda do_setlocale=True: "cp1252")
    world.use(world.seed)
    assert "ünïcode" in updater._git_cmd(["log", "-1", "--format=%s"]).stdout


# ── the first install (the bootstraps) ────────────────────────────────────

def _fresh(world, name):
    app = world.tmp / name
    git(world.tmp, "init", "-q", str(app))
    git(app, "config", "remote.origin.url", str(world.origin))
    signers = world.tmp / f"{name}-signers"
    signers.write_text(world.key.line() + "\n")
    return app, signers


def test_a_first_install_checks_out_the_newest_verified_release(world, monkeypatch):
    # The installer stated 0.2.0: what it may take starts there, whatever the tree states now
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 2, 0))
    first = world.commit("v2\n")
    world.tag("v0.2.0", first)
    second = world.commit("v3\n")
    world.tag("v0.3.0", second)
    world.tag("v0.4.0", world.commit("v4\n"), key=Key())     # not on the installer's list
    world.commit("v5, unreleased\n")
    app, signers = _fresh(world, "app")
    release = updater.install_release(str(app), str(signers))
    assert release.name == "v0.3.0"
    assert git(app, "rev-parse", "HEAD") == second
    assert git(app, "symbolic-ref", "--short", "HEAD") == "main"
    assert (app / "app.txt").read_text() == "v3\n"


def test_a_first_install_with_no_signed_release_takes_none(world):
    world.lightweight("v0.2.0", world.commit("v2\n"))
    app, signers = _fresh(world, "app")
    assert updater.install_release(str(app), str(signers)) is None
    assert not (app / "app.txt").exists()


def _payload_list(world, *keys):
    signers = world.tmp / "payload-signers"
    signers.write_text("".join(k.line() + "\n" for k in keys))
    return str(signers)


def test_a_newer_installer_moves_a_clone_past_a_rewritten_history(world, monkeypatch):
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    world.update()
    git(world.seed, "checkout", "-q", "--orphan", "rewritten")
    rewritten = world.commit("v3, rewritten\n", signers=[world.key], version="0.3.0")
    world.tag("v0.3.0", rewritten)
    assert world.check().rewrite.name == "v0.3.0"
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    assert updater.install_release(str(world.managed), _payload_list(world, world.key)).name == "v0.3.0"
    assert world.head() == rewritten


def test_an_installer_no_newer_than_the_clone_never_moves_it(world, monkeypatch):
    """Round 2's A: an old installer's list must not undo a rotation the clone
    took, nor take it past a rewrite without a reinstall."""
    stolen, new = world.key, Key()
    rotating = world.commit("v2\n", signers=[new], version="0.3.0")
    world.tag("v0.3.0", rotating)                        # signed by the old key, rotates it out
    world.update()
    git(world.seed, "checkout", "-q", "--orphan", "thief")
    thief = world.commit("v9\n", signers=[stolen], version="0.9.0")
    world.tag("v0.9.0", thief, key=stolen)
    assert world.check().offered is None                 # the clone's own list refuses it
    for installer in ((0, 2, 0), (0, 3, 0)):             # an older installer, the same one
        monkeypatch.setattr(updater, "installer_version", lambda installer=installer: installer)
        assert updater.install_release(str(world.managed), _payload_list(world, stolen)) is None
        assert world.head() == rotating


def test_a_newer_installer_never_moves_a_clone_to_a_lower_version(world, monkeypatch):
    """Round 2's B: at a release whose own list drops its signer nothing HEAD
    holds verifies, and the version the tree states still holds the line."""
    k0, k1, k2 = world.key, Key(), Key()
    v3 = world.commit("v3\n", signers=[k1], version="0.3.0")
    world.tag("v0.3.0", v3, key=k0)
    world.update()
    v4 = world.commit("v4\n", signers=[k2], version="0.4.0")
    world.tag("v0.4.0", v4, key=k1)
    world.update()
    assert world.head() == v4
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 5, 0))
    assert updater.install_release(str(world.managed), _payload_list(world, k0)) is None
    assert world.head() == v4


def test_the_release_a_clones_own_list_no_longer_verifies_is_up_to_date(world):
    k0, k1 = world.key, Key()
    v3 = world.commit("v3\n", signers=[k1], version="0.3.0")
    world.tag("v0.3.0", v3, key=k0)
    world.update()
    survey = world.check()
    assert (survey.held, survey.refused, survey.offered) == ("v0.3.0", [], None)


def test_a_first_install_runs_as_the_bootstraps_run_it(world):
    # The installer's payload is the project's own tree, and it takes no release under the version that tree states
    # (install_release's min_version): the release is tagged at that version, whatever it is now.
    name = "v" + ".".join(map(str, updater.installer_version()))
    tip = world.commit("v2\n")
    world.tag(name, tip)
    app, signers = _fresh(world, "app")
    command = [sys.executable, "-B", "-m", "desktop.updater", "install-release", str(app), str(signers)]
    result = subprocess.run(command, cwd=str(get_project_root()), capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(app, "rev-parse", "HEAD") == tip
    git(world.seed, "push", "-q", "origin", f":refs/tags/{name}")
    again = subprocess.run(command, cwd=str(get_project_root()), capture_output=True, text=True)
    assert again.returncode == 3, again.stdout + again.stderr


# ── a tree with edits of its own ──────────────────────────────────────────

@pytest.fixture
def released(world):
    tip = world.commit("v2\n")
    world.tag("v0.2.0", tip)
    return world, tip


def test_managed_tree_sets_its_edits_aside_and_moves(released, tmp_path):
    world, tip = released
    tree = world.managed
    (tree / "app.txt").write_text("v1 hot-patched\n")

    old_hash, release, error, set_aside = world.update(tree)

    assert error is None
    assert old_hash == world.base
    assert world.head(tree) == tip
    assert (tree / "app.txt").read_text() == "v2\n"
    assert set_aside.parent == get_data_dir() / "local-edits"
    # The patch is the edit itself: applied on the commit it was made on, it
    # gives the hot-patched file back.
    restore = tmp_path / "restore"
    git(tree, "worktree", "add", "-q", "--detach", str(restore), world.base)
    git(restore, "apply", str(set_aside))
    assert (restore / "app.txt").read_text() == "v1 hot-patched\n"


def test_working_tree_keeps_its_edits_and_refuses(released):
    world, _ = released
    tree = world.working
    (tree / "app.txt").write_text("v1 work in progress\n")

    old_hash, release, error, set_aside = world.update(tree)

    assert error == "the checkout has local modifications"
    assert (release, set_aside) == (None, None)
    assert world.head(tree) == world.base
    assert (tree / "app.txt").read_text() == "v1 work in progress\n"
    assert not (get_data_dir() / "local-edits").exists()


def test_working_tree_with_commits_of_its_own_is_never_moved(released):
    world, _ = released
    tree = world.working
    (tree / "app.txt").write_text("my own\n")
    git(tree, "commit", "-qam", "mine")
    mine = world.head(tree)
    survey = world.check(tree)
    assert survey.offered is None and survey.rewrite.name == "v0.2.0"
    world.update(tree)
    assert world.head(tree) == mine


def test_clean_managed_tree_sets_nothing_aside(released):
    world, tip = released
    old_hash, release, error, set_aside = world.update()
    assert (error, set_aside) == (None, None)
    assert world.head() == tip
    assert not (get_data_dir() / "local-edits").exists()


def test_a_refusal_is_said_in_the_dialog_only_when_nothing_is_offered():
    offered = updater.Release("v0.2.0", (0, 2, 0), "0" * 40)
    refused = [("v0.3.0", "the ssh-ed25519 key that signed is not listed for 'git'")]
    heading, lines = updater.survey_words(updater.Survey(offered=offered, refused=refused))
    assert heading == "Sautium 0.2.0 is available" and not any("v0.3.0" in line for line in lines)
    heading, lines = updater.survey_words(updater.Survey(refused=refused))
    assert heading == "No update was installed" and "v0.3.0" in lines[-1]


def test_a_tag_held_must_be_one_head_contains(world):
    """A tag that does not verify on a commit HEAD does NOT contain is a
    refusal, not held."""
    later = world.commit("v2\n")
    world.tag("v0.2.0", later, key=Key())
    survey = world.check()
    assert (survey.held, survey.refused[0][0]) == (None, "v0.2.0")


def test_held_tags_cost_one_git_process_however_many(world, monkeypatch):
    for i in range(30):
        world.tag(f"v9.0.{i}", world.base, key=Key())
    calls = []
    real = updater._git_cmd
    def counting(args, cwd=None, timeout=30):
        calls.append(args[0])
        return real(args, cwd, timeout)
    monkeypatch.setattr(updater, "_git_cmd", counting)
    survey = world.check()
    assert survey.held == "v9.0.29" and survey.refused == []
    assert calls.count("rev-list") == 1 and calls.count("merge-base") == 0


def test_the_updaters_name_filter_agrees_with_the_verifier():
    for name in (b"v999999.0.0", b"v1000000.0.0", b"v1.0.1234567", b"v0.2.0"):
        assert bool(updater._RELEASE_NAME.fullmatch(name)) == \
            (release_verify.parse_version(name.decode()) is not None)


def test_a_tree_that_states_no_version_reads_as_the_lowest():
    assert updater._stated_version("") == (0, 0, 0)
    assert updater._stated_version('VERSION = "0.3.1"\n') == (0, 3, 1)


def test_a_newer_installer_never_moves_a_clone_to_its_own_version(world, monkeypatch):
    tip = world.commit("v2\n", version="0.3.0")
    world.tag("v0.3.0", tip)
    world.update()
    git(world.seed, "checkout", "-q", "--orphan", "same")
    same = world.commit("v3 same version\n", signers=[world.key], version="0.3.0")
    world.tag("v0.3.0", same)                               # moved; the same version on another history
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 4, 0))
    assert updater.install_release(str(world.managed), _payload_list(world, world.key)) is None
    assert world.head() == tip


def test_an_unreachable_origin_fails_a_reinstall_loudly(world, monkeypatch, tmp_path):
    world.commit("v2\n", version="0.2.0")
    git(world.managed, "pull", "-q", "--ff-only", "origin", "main")
    git(world.managed, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    with pytest.raises(updater.UpdateError):
        updater.install_release(str(world.managed), _payload_list(world, world.key))


# ── the host agent's verifier: the same judgement over tags already fetched ──

def _host_fetch(tree) -> None:
    """What scripts/host_agent.py fetches before its verifier runs."""
    git(tree, "fetch", "-q", "--no-tags", "--prune", "origin", "+refs/tags/v*:refs/sautium/releases/v*")


def _git_state(tree) -> dict:
    """Every file of the git folder with its bytes: a read-only verifier
    leaves it as it was."""
    folder = Path(tree) / ".git"
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _fetched(world, tree=None) -> updater.Survey:
    tree = str(tree or world.managed)
    _host_fetch(tree)
    before = _git_state(tree)
    found = updater.survey_fetched(updater.installed_signers(tree), updater._rev("HEAD", tree), tree)
    assert _git_state(tree) == before
    return found


def _same(a: updater.Survey, b: updater.Survey) -> None:
    assert (a.installed, a.offered, a.rewrite, a.refused, a.fork) == \
        (b.installed, b.offered, b.rewrite, b.refused, b.fork)


def test_the_fetched_survey_offers_what_the_launchers_does(world):
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    world.lightweight("v0.2.5", tip)
    world.tag("v0.3.0", world.commit("v3\n", version="0.3.0"), key=Key())
    fetched = _fetched(world)
    _same(fetched, world.check())
    assert fetched.offered.commit == tip
    assert [name for name, _ in fetched.refused] == ["v0.3.0", "v0.2.5"]


def test_the_fetched_survey_walks_a_rotation_and_refuses_the_stolen_key(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.3.1", world.commit("stolen\n", version="0.3.1"), key=a)
    fetched = _fetched(world)
    _same(fetched, world.check())
    assert fetched.offered.name == "v0.3.0" and fetched.refused[0][0] == "v0.3.1"


def test_the_fetched_survey_says_a_rewrite_and_a_fork(rotated):
    world, a, r, b, r0, r1 = rotated
    world.tag("v0.3.5", off_main(world, r0, "beside r1\n", signers=[a, r]))
    fetched = _fetched(world)
    _same(fetched, world.check())
    assert fetched.fork == ("v0.3.5", "v0.3.0")
    world.tag("v0.9.0", git(world.seed, "commit-tree", git(world.seed, "rev-parse", "HEAD^{tree}"),
                            "-m", "rewritten"), key=b)
    fetched = _fetched(world)
    _same(fetched, world.check())
    assert fetched.rewrite.name == "v0.9.0"


def test_the_fetched_survey_needs_no_network(world):
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    _host_fetch(str(world.managed))
    git(world.managed, "remote", "set-url", "origin", str(world.tmp / "gone.git"))
    found = updater.survey_fetched(updater.installed_signers(str(world.managed)),
                                   updater._rev("HEAD", str(world.managed)), str(world.managed))
    assert found.offered.commit == tip


# ── a move that is cut ────────────────────────────────────────────────────
# git lays files in the index's order, HEAD last. `m.slow` goes through a
# smudge filter that stands where the test wants git cut: a.txt is laid by
# then, z.txt not.

class Cut:
    """The managed tree with a release to move to, and the filter's handle."""

    def __init__(self, world, tree, monkeypatch):
        self.world, self.tree = world, tree
        self.at, self.hold = world.tmp / "at-m", world.tmp / "hold"
        os.mkfifo(self.hold)
        self.how = world.tmp / "how"
        self.do("pass")
        smudge = world.tmp / "smudge.sh"
        smudge.write_text(f"""#!/bin/sh
how=$(cat {self.how})
case $how in
  hold) touch {self.at}; cat {self.hold} >/dev/null;;
  once) echo pass > {self.how}; touch {self.at}; cat {self.hold} >/dev/null;;
  refuse-new) if grep -q new; then exit 1; fi; echo old; exit 0;;
  refuse) exit 1;;
esac
exec cat
""")
        smudge.chmod(0o755)
        self.config = {"filter.slow.smudge": str(smudge), "filter.slow.clean": "cat",
                       "filter.slow.required": "true"}
        for name, text in {".gitattributes": "*.slow filter=slow\n", "a.txt": "old\n", "m.slow": "old\n",
                           "z.txt": "old\n", "left_out.txt": "old\n"}.items():
            (world.seed / name).write_text(text)
        git(world.seed, "add", ".")
        self.old = world.commit("v2\n")
        world.tag("v0.2.0", self.old)
        world.update(tree)
        for key, value in self.config.items():
            git(tree, "config", key, value)
        for name in ("a.txt", "m.slow", "z.txt"):
            (world.seed / name).write_text("new\n")
        (world.seed / "left_out.txt").unlink()
        (world.seed / "added.txt").write_text("new\n")
        git(world.seed, "add", ".")
        self.new = world.commit("v3\n")
        world.tag("v0.3.0", self.new)
        world.use(tree)
        assert self.files() == ["old", "old", "old"]

    def do(self, how):
        self.how.write_text(how)

    def files(self, tree=None):
        return [(( tree or self.tree) / name).read_text().strip() if ((tree or self.tree) / name).exists() else None
                for name in ("a.txt", "m.slow", "z.txt")]

    def killed(self, code="updater.reset_to_release()", kill_git=True, tree=None):
        """`code` in a process of its own, killed with git in the middle."""
        self.do("hold")
        run = subprocess.Popen([sys.executable, "-c", "from desktop import updater, utils\n"
                                "from pathlib import Path\n"
                                f"utils.get_project_root = lambda: Path({str(self.tree)!r})\n{code}"],
                               cwd=str(get_project_root()))
        while not self.at.exists():
            assert run.poll() is None
            threading.Event().wait(0.02)
        tree = tree or self.tree
        gits = updater._gits_at(tree.resolve())
        assert gits
        run.kill()
        run.wait()
        if kill_git:
            for process in gits:
                process.kill()
            psutil.wait_procs(gits)
            self.go_on()
        self.at.unlink()
        self.do("pass")
        return gits

    def go_on(self):
        """The filter's shell, wherever it stands, reads its end of file."""
        try:
            os.close(os.open(self.hold, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass

    def whole(self, commit, files):
        git_dir = self.tree / ".git"
        assert self.world.head(self.tree) == commit and self.files() == [files] * 3
        assert not updater.tree_cut() and not (git_dir / updater.MOVE_MARK).exists()
        assert git(self.tree, "status", "--porcelain") == ""


@pytest.fixture
def cut(world, monkeypatch):
    made = Cut(world, world.managed, monkeypatch)
    yield made
    made.go_on()


def test_a_move_killed_in_the_middle_is_finished_by_whoever_comes_next(cut):
    cut.killed()
    assert cut.files() == ["new", None, "old"] and cut.world.head(cut.tree) == cut.old
    assert (cut.tree / ".git" / "index.lock").exists()
    assert updater.tree_cut()
    assert updater.settle() == cut.new
    cut.whole(cut.new, "new")
    assert updater.settle() is None


def test_a_cut_move_that_cannot_be_finished_is_undone(cut):
    cut.killed()
    cut.do("refuse-new")
    assert (cut.tree / "added.txt").exists()
    assert updater.settle() == cut.old
    # no file of the other version stays: a migration would run with this one
    assert not (cut.tree / "added.txt").exists() and (cut.tree / "left_out.txt").read_text() == "old\n"
    cut.whole(cut.old, "old")
    cut.do("pass")
    assert cut.world.update(cut.tree)[2] is None        # and the next update goes through
    cut.whole(cut.new, "new")


def test_a_move_undone_deletes_nothing_a_link_leads_to(cut, monkeypatch):
    theirs, real = cut.world.tmp / "theirs", updater._files_between
    theirs.mkdir()
    (theirs / "keep.txt").write_text("a person's\n")
    cut.killed()
    cut.do("refuse-new")
    (cut.tree / "lent").symlink_to(theirs)
    monkeypatch.setattr(updater, "_files_between", lambda *a: [*real(*a), "lent/keep.txt"])    # added by the release
    assert updater.settle() == cut.old
    assert not (cut.tree / "added.txt").exists() and (theirs / "keep.txt").exists()


def test_a_cut_move_that_can_be_neither_keeps_its_mark_for_the_next_try(cut):
    cut.killed()
    cut.do("refuse")
    with pytest.raises(updater.TreeCut) as said:
        updater.settle()
    assert "two versions" in said.value.words
    assert updater.tree_cut()
    cut.do("pass")
    assert updater.settle() == cut.new
    cut.whole(cut.new, "new")


def test_a_git_that_outlived_its_launcher_is_waited_for_never_raced(cut):
    """The launcher was killed and its git lays files on: the lock is a
    living one."""
    [*gits] = cut.killed(kill_git=False)
    settled = []
    waiter = threading.Thread(target=lambda: settled.append(updater.settle()))
    waiter.start()
    waiter.join(1)
    assert waiter.is_alive() and (cut.tree / ".git" / "index.lock").exists()
    cut.go_on()
    waiter.join(30)
    assert settled == [cut.new] and not any(p.is_running() for p in gits)
    cut.whole(cut.new, "new")


def test_a_move_past_its_time_ends_with_its_whole_process_tree_and_is_settled(cut, monkeypatch):
    """`git` may be a wrapper (MinGit's is): the git behind it is ended too,
    and the update it cut goes on to its end."""
    wrapper = cut.world.tmp / "wrapped-git"
    wrapper.write_text("#!/bin/sh\ngit \"$@\"\nexit $?\n")
    wrapper.chmod(0o755)
    monkeypatch.setattr(updater, "_git", lambda: str(wrapper))
    monkeypatch.setattr(updater, "_MOVE_SECONDS", 2)
    cut.do("once")
    old_hash, release, error, _ = updater.reset_to_release()
    assert (old_hash, release.name, error) == (cut.old, "v0.3.0", None)
    assert cut.at.exists()                              # it did stand there
    cut.whole(cut.new, "new")


def test_a_move_git_refuses_leaves_the_old_version_whole_and_says_why(cut):
    cut.do("refuse-new")
    old_hash, release, error, _ = updater.reset_to_release()
    assert release is None and "smudge filter" in error
    cut.whole(cut.old, "old")


def test_a_lock_an_older_updater_left_is_cleared_and_the_mix_set_aside(cut):
    """Before 0.3.20 a cut move left the lock and no word of itself: the
    version HEAD names comes back, and what differed is kept as a patch, for
    nobody can tell the mix from an edit."""
    cut.killed()
    (cut.tree / ".git" / updater.MOVE_MARK).unlink()
    assert updater.tree_cut()
    assert updater.settle() == cut.old
    # Whose this one is nobody can tell either: the next update lays its own
    assert git(cut.tree, "status", "--porcelain") == "?? added.txt"
    (cut.tree / "added.txt").unlink()
    cut.whole(cut.old, "old")
    [patch] = (get_data_dir() / "local-edits").iterdir()
    assert "+new" in patch.read_text()


def test_a_fetchs_lock_is_cleared_and_edits_stay(cut):
    git_dir = cut.tree / ".git"
    (git_dir / "shallow.lock").write_text("")
    (git_dir / "refs" / "heads" / "main.lock").write_text("")
    (cut.tree / "a.txt").write_text("mine\n")
    assert not updater.tree_cut()           # nothing was being moved: the start goes on
    assert updater.check_for_updates().offered.name == "v0.3.0"
    assert not updater._left_locks(git_dir) and (cut.tree / "a.txt").read_text() == "mine\n"


def test_a_check_holds_no_lock_that_reads_as_a_cut_move(cut):
    """The start's own check runs beside the start: its fetch's locks made it
    finish an update nobody cut."""
    probe = cut.tree / ".git" / updater.PROBE_DIR
    probe.mkdir(exist_ok=True)
    (probe / "shallow.lock").write_text("")
    assert not updater.tree_cut()


def test_a_git_at_work_stops_an_update_and_says_nothing_of_two_versions(cut, monkeypatch):
    """The services come back up after it: the tree is one version's."""
    (cut.tree / ".git" / "shallow.lock").write_text("")
    monkeypatch.setattr(updater, "_MOVE_SECONDS", 0.2)
    at_work = subprocess.Popen(["git", "cat-file", "--batch"], cwd=cut.tree, stdin=subprocess.PIPE)
    try:
        old_hash, release, error, _ = updater.reset_to_release()
        assert (old_hash, release) == (cut.old, None) and "another git" in error
        assert updater.check_for_updates() is None
        assert (cut.tree / ".git" / "shallow.lock").exists()
    finally:
        at_work.stdin.close()
        at_work.wait(10)


def test_a_lock_taken_since_is_a_live_gits(cut):
    lock = cut.tree / ".git" / "shallow.lock"
    lock.write_text("")
    left = updater._left_locks(cut.tree / ".git")
    os.utime(lock, ns=(1, 1))
    updater._drop_locks(left)
    assert lock.exists()


def test_a_lock_alone_that_its_git_gave_back_is_no_cut_move(cut, monkeypatch):
    lock = cut.tree / ".git" / "index.lock"
    lock.write_text("")
    monkeypatch.setattr(updater, "_gits_at", lambda tree: lock.unlink() or [])
    assert updater.settle() is None
    cut.whole(cut.old, "old")


@pytest.mark.parametrize("left", [b"", b"\0" * 512], ids=["empty", "zeroes"])
def test_a_damaged_index_is_made_again(cut, left):
    """What a power cut makes of a file that was not on the disk yet: every
    git reads it first, and no move got past it."""
    cut.killed()
    (cut.tree / "gone.txt").write_text("")
    (cut.tree / ".git" / "index").write_bytes(left)
    assert updater.settle() == cut.new
    assert cut.files() == ["new"] * 3 and not updater.tree_cut()
    assert git(cut.tree, "status", "--porcelain") == "?? gone.txt"


@pytest.mark.parametrize("broken", ["_write_mark", "_drop_locks"])
def test_a_disk_that_refuses_the_mending_is_a_tree_still_cut(cut, monkeypatch, broken):
    """A full disk, a scanner that holds the lock: said, and nothing starts."""
    cut.killed()
    (cut.tree / ".git" / updater.MOVE_MARK).unlink()

    def refused(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(updater, broken, refused)
    with pytest.raises(updater.TreeCut) as said:
        updater.settle()
    assert "No space left" in said.value.words and updater.tree_cut()


def test_a_file_the_power_left_full_of_zeroes_is_laid_again(cut):
    """The move was finished and its files not yet on the disk: NTFS brings
    back a file's size and time without its bytes, and git, which goes by the
    two, called it unchanged."""
    cut.world.update(cut.tree)
    git(cut.tree, "config", "core.trustctime", "false")         # as on Windows, whose ctime never moves
    left = cut.tree / "a.txt"
    os.utime(left, (1_700_000_000, 1_700_000_000))              # older than the index, as after a slow flush
    git(cut.tree, "update-index", "--refresh")
    was = left.stat()
    left.write_bytes(b"\0" * was.st_size)
    os.utime(left, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert git(cut.tree, "status", "--porcelain") == ""         # so it is not seen
    updater._write_mark(cut.tree / ".git" / updater.MOVE_MARK, cut.old, cut.new, "v0.3.0")
    assert updater.settle() == cut.new
    cut.whole(cut.new, "new")


def test_a_release_is_on_the_disk_before_its_move_begins(cut, monkeypatch):
    """A release of few files is fetched as loose objects, which git leaves in
    the system's cache: HEAD would name a commit the power took."""
    heard, real = [], updater._git_bytes
    monkeypatch.setattr(updater, "_git_bytes", lambda args, *a, flushed=False, **kw: heard.append(
        (args[0], flushed)) or real(args, *a, flushed=flushed, **kw))
    cut.world.update(cut.tree)
    moved = heard.index(("reset", True))
    assert heard[:moved].count(("fetch", True)) == 1


def test_a_whole_move_whose_mark_stays_is_no_failed_update(cut, monkeypatch):
    """A scanner holds the mark: the update is done, and the next start
    strikes it off — or says it cannot, never comes back for it for ever."""
    def held(mark, cwd):
        raise PermissionError(13, "in use")
    strike_off = updater._strike_off
    monkeypatch.setattr(updater, "_strike_off", held)
    _, release, error, _ = updater.reset_to_release()
    assert (release.name, error) == ("v0.3.0", None) and updater.tree_cut()
    with pytest.raises(updater.TreeCut):
        updater.settle()
    monkeypatch.setattr(updater, "_strike_off", strike_off)
    assert updater.settle() == cut.new
    cut.whole(cut.new, "new")


@pytest.mark.parametrize("finished", [True, False])
def test_a_settled_moves_files_are_on_the_disk_before_its_mark_goes(cut, monkeypatch, finished):
    cut.killed()
    if not finished:
        cut.do("refuse-new")
    flushed, real = set(), os.fsync
    mark = cut.tree / ".git" / updater.MOVE_MARK
    monkeypatch.setattr(updater.os, "fsync", lambda fd: flushed.add(
        (os.path.basename(os.readlink(f"/proc/self/fd/{fd}")), mark.exists())) or real(fd))
    assert updater.settle() == (cut.new if finished else cut.old)
    assert {("a.txt", True), ("m.slow", True), ("z.txt", True)} <= flushed


def test_a_finished_moves_files_are_on_the_disk_before_its_mark_goes(cut, monkeypatch):
    flushed, real = [], os.fsync
    mark = cut.tree / ".git" / updater.MOVE_MARK
    monkeypatch.setattr(updater.os, "fsync", lambda fd: flushed.append(
        (os.path.basename(os.readlink(f"/proc/self/fd/{fd}")), mark.exists())) or real(fd))
    cut.world.update(cut.tree)
    assert {("a.txt", True), ("m.slow", True), ("z.txt", True)} <= set(flushed)
    cut.whole(cut.new, "new")


def test_a_lock_in_a_developers_checkout_is_his(cut):
    working = cut.world.working
    (working / ".git" / "index.lock").write_text("")
    cut.world.use(working)
    assert not updater.tree_cut()
    updater.reset_to_release()
    assert (working / ".git" / "index.lock").exists()


def test_a_first_checkout_that_is_cut_is_finished(cut, monkeypatch):
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 2, 0))
    app, signers = _fresh(cut.world, "app")
    for key, value in cut.config.items():
        git(app, "config", key, value)
    cut.killed(f"updater.installer_version = lambda: (0, 2, 0)\n"
               f"updater.install_release({str(app)!r}, {str(signers)!r})", tree=app)
    assert updater._rev("HEAD", str(app)) is None and cut.files(app) == ["new", None, None]
    assert updater.settle(str(app)) == cut.new
    assert git(app, "rev-parse", "main") == cut.new and cut.files(app) == ["new"] * 3
    assert git(app, "status", "--porcelain") == ""


def test_an_installer_gets_past_a_cut_first_checkout_with_no_mark(cut, monkeypatch):
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 2, 0))
    app, signers = _fresh(cut.world, "app")
    (app / ".git" / "index.lock").write_text("")
    assert updater.install_release(str(app), str(signers)).name == "v0.3.0"
    assert cut.files(app)[0] == "new"


class Services:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a: self.calls.append(name) or True


def test_no_service_starts_on_a_tree_of_two_versions(cut, monkeypatch):
    monkeypatch.setattr(updater, "_update_failed", lambda config, step, error: None)
    services = Services()
    cut.do("refuse-new")
    assert updater.perform_update(services, {})[0] is False         # undone: whole, and started again
    assert services.calls == ["stop_backend", "start_backend"]
    services.calls.clear()
    (cut.tree / "m.slow").unlink()              # so the way back has to lay it as well
    cut.do("refuse")
    with pytest.raises(updater.UpdateStopped, match="two versions") as stopped:
        updater.perform_update(services, {})
    assert services.calls == ["stop_backend"] and not stopped.value.moved


def test_the_update_button_over_a_cut_tree_finishes_the_cut_one(cut, monkeypatch):
    """It moved the tree forward, found nothing newer to offer, and started
    the services from a process of the version before."""
    monkeypatch.setattr(updater, "_update_failed", lambda config, step, error: None)
    services, said = Services(), []
    cut.killed()
    cut.do("refuse")
    with pytest.raises(updater.UpdateStopped, match="two versions"):
        updater.perform_update(services, {}, progress_cb=said.append)
    cut.do("pass")
    assert updater.perform_update(services, {}, progress_cb=said.append) == (True, [], True, False)
    assert services.calls == ["stop_backend"] * 2       # stopped before it, started by nobody
    assert said == ["Downloading updates...", updater.FINISHING] * 2
    cut.whole(cut.new, "new")


def test_an_update_whose_database_step_fails_stops_there_and_says_so(world, monkeypatch):
    """It read "Update complete — restarting" (until 2026-12-23)."""
    from desktop import db_init
    migrations = world.seed / "desktop" / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    (migrations / "200_new.sql").write_text("SELECT 1;\n")
    git(world.seed, "add", ".")
    world.tag("v0.2.0", world.commit("v2\n"))
    world.use(world.managed)
    failed = []
    monkeypatch.setattr(updater, "_update_failed", lambda config, step, error: failed.append(step))

    def broken(*a, **k):
        raise RuntimeError("column \"kind\" does not exist")
    monkeypatch.setattr(db_init, "run_migrations", broken)
    services, said = Services(), []
    with pytest.raises(updater.UpdateStopped) as stopped:
        updater.perform_update(services, {}, progress_cb=said.append)
    assert str(stopped.value) == ("Sautium 0.2.0 is in place, but its change to the database failed: "
                                  "column \"kind\" does not exist")
    assert stopped.value.moved and failed == ["migration"]
    assert services.calls == ["stop_backend"]
    assert not any("complete" in line for line in said)


# ── a bundled copy, which a first start that could not reach origin leaves ─

class Copy:
    """The managed tree as a bootstrap lays it from an installer of v0.2.0:
    the release's files without what no installer carries, a stamp, no
    repository; beside them what the launcher downloaded since."""

    def __init__(self, world, monkeypatch):
        self.world, self.tree = world, world.managed
        (world.seed / "docs").mkdir()
        (world.seed / "docs" / "read me.md").write_text("not in an installer\n")
        git(world.seed, "add", "docs")
        self.release = world.commit("v2\n", version="0.2.0")
        world.tag("v0.2.0", self.release)
        git(self.tree, "pull", "-q", "origin", "main")
        updater._remove_repository(self.tree / ".git")
        (self.tree / "docs" / "read me.md").unlink()
        (self.tree / "docs").rmdir()
        (self.tree / ".sautium_build").write_text("0.2.0+0123456789ab\n")
        (self.tree / "pgsql").mkdir()
        (self.tree / "pgsql" / "postgres").write_text("downloaded\n")
        os.utime(self.tree / "app.txt", ns=(1, 1))
        monkeypatch.setattr(updater, "REPOSITORY", str(world.origin))

    def is_a_copy(self) -> bool:
        assert (self.tree / "pgsql" / "postgres").read_text() == "downloaded\n"
        assert (self.tree / "app.txt").stat().st_mtime_ns == 1          # as it lay: the node runs on it
        born = (self.tree / ".git").exists() and updater._rev("HEAD") is not None
        assert born != ((self.tree / ".sautium_build").exists())
        return not born


@pytest.fixture
def copy(world, monkeypatch):
    made = Copy(world, monkeypatch)
    world.use(made.tree)
    return made


def test_a_bundled_copy_becomes_a_checkout_and_is_updated_as_any(copy, monkeypatch):
    """It said "Refresh Registries" and took no update until its owner ran
    another installer (until 2026-12-26)."""
    world = copy.world
    survey = world.check()
    assert (survey.installed.name, survey.offered) == ("v0.2.0", None)
    assert not copy.is_a_copy() and updater.installed_build() is None
    assert world.head() == copy.release and git(copy.tree, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert (copy.tree / "docs" / "read me.md").read_text() == "not in an installer\n"
    assert git(copy.tree, "status", "--porcelain", "--untracked-files=no") == ""

    world.tag("v0.3.0", world.commit("v3\n", version="0.3.0"))
    assert world.check().offered.name == "v0.3.0"
    services = Services()
    assert updater.perform_update(services, {})[0] is True
    assert (copy.tree / "app.txt").read_text() == "v3\n" and (copy.tree / "pgsql" / "postgres").exists()


def test_a_copy_older_than_the_newest_release_is_offered_it_at_once(copy):
    copy.world.tag("v0.3.0", copy.world.commit("v3\n", version="0.3.0"))
    survey = copy.world.check()
    assert (survey.installed.name, survey.offered.name) == ("v0.2.0", "v0.3.0")
    assert copy.world.head() == copy.release and not copy.is_a_copy()


def test_a_copy_is_judged_from_its_own_release_on(copy):
    """As a first clone is: a release below it, of a history since rewritten,
    is nothing it continues."""
    copy.world.tag("v0.1.5", off_main(copy.world, copy.world.base, "before the rewrite\n"))
    survey = copy.world.check()
    assert (survey.installed.name, survey.fork) == ("v0.2.0", None) and not copy.is_a_copy()


def test_a_copy_that_cannot_reach_origin_stays_one_and_asks_again(copy):
    away = copy.world.origin.with_name("away.git")
    copy.world.origin.rename(away)
    for _ in range(2):
        assert copy.world.check() is None and copy.is_a_copy()
    away.rename(copy.world.origin)
    assert copy.world.check().installed.name == "v0.2.0" and not copy.is_a_copy()


@pytest.mark.parametrize("tagged", ["by nobody", "by a stranger", "not at all"])
def test_a_copy_of_no_signed_release_is_said_to_be_none(copy, tagged):
    world = copy.world
    git(world.origin, "tag", "-d", "v0.2.0")
    if tagged == "by nobody":
        world.lightweight("v0.2.0", copy.release)
    elif tagged == "by a stranger":
        git(world.seed, "tag", "-d", "v0.2.0")
        world.tag("v0.2.0", copy.release, key=Key())
    world.tag("v0.3.0", world.commit("v3\n", version="0.3.0"))
    with pytest.raises(updater.NotARelease) as said:
        world.check()
    assert str(said.value) == updater.NOT_A_RELEASE and copy.is_a_copy()


@pytest.mark.parametrize("step", ["init", "config", "read-tree", "checkout-index", "update-ref"])
def test_a_copy_cut_on_its_way_is_a_copy_still_and_the_next_check_finishes_it(copy, monkeypatch, step):
    real = updater._git_bytes

    def cut(args, *rest, **how):
        if step in args:
            if step == "init":                          # the power leaves files of zeroes
                (copy.tree / ".git" / "objects").mkdir(parents=True)
                (copy.tree / ".git" / "config").write_bytes(bytes(40))
            raise updater.UpdateError("cut")
        return real(args, *rest, **how)
    with monkeypatch.context() as during:
        during.setattr(updater, "_git_bytes", cut)
        assert copy.world.check() is None
    assert copy.is_a_copy() and not updater.tree_cut()
    assert copy.world.check().installed.name == "v0.2.0" and not copy.is_a_copy()


def test_a_file_of_the_persons_own_stays_through_an_update_and_a_cut_one(world):
    """Only a first checkout over a copy clears what git does not know."""
    own = world.managed / "desktop" / "own.py"
    own.write_text("mine\n")
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    assert world.update()[1].name == "v0.2.0" and own.exists()
    (world.managed / ".git" / "index.lock").write_text("")
    assert updater.settle() == tip and own.exists()


@pytest.fixture
def met(monkeypatch):
    """Set as somebody has to wait for the tree."""
    came, lock = threading.Event(), updater._turn

    class Turn:
        def __enter__(self):
            if not lock.acquire(blocking=False):
                came.set()
                lock.acquire()

        def __exit__(self, *_):
            lock.release()
    monkeypatch.setattr(updater, "_turn", Turn())
    return came


def test_two_looks_at_once_take_the_tree_in_turn(copy, met, monkeypatch):
    """The start's look still waits for origin as the person presses Check for
    Updates, then Update Now. It went on with the version it had read, and
    the tree was at the old release again."""
    world, asking, real = copy.world, threading.Event(), updater.survey
    newer = world.commit("v3\n", version="0.3.0")
    world.tag("v0.3.0", newer)

    def lagging(*args, **how):
        found = real(*args, **how)
        if threading.current_thread() is start:
            asking.set()
            met.wait(30)            # the button's look is there: it waits, or is through with the tree
        return found

    def button():
        updater.check_for_updates()
        updater.perform_update(Services(), {})
        met.set()
    monkeypatch.setattr(updater, "survey", lagging)
    start, second = threading.Thread(target=updater.check_for_updates), threading.Thread(target=button)
    start.start()
    assert asking.wait(30)
    second.start()
    for thread in (start, second):
        thread.join(60)
    assert world.head() == newer and (copy.tree / "app.txt").read_text() == "v3\n"
    assert git(copy.tree, "status", "--porcelain", "--untracked-files=no") == ""


def test_an_update_stops_nothing_before_its_turn(world, met):
    tip = world.commit("v2\n", version="0.2.0")
    world.tag("v0.2.0", tip)
    world.use(world.managed)
    services = Services()
    update = threading.Thread(target=lambda: (updater.perform_update(services, {}), met.set()))
    with updater._turn:
        update.start()
        assert met.wait(30) and services.calls == []
    update.join(60)
    assert services.calls and world.head() == tip


def test_what_a_copy_was_not_given_whole_is_written_again(copy, monkeypatch):
    """On a full disk git makes each file, cannot fill it and goes on to the
    next (seen on a real one, 2026-12-25). The empty ones were no longer
    missing: the next check named HEAD over them, and the next update set them
    aside as the person's own edits."""
    page, real = copy.tree / "docs" / "read me.md", updater._git_bytes

    def full(args, *rest, **how):
        done = real(args, *rest, **how)
        if "checkout-index" in args:
            page.write_bytes(b"")
            done.returncode, done.stderr = 1, b"error: unable to write file docs/read me.md\n"
        return done
    with monkeypatch.context() as during:
        during.setattr(updater, "_git_bytes", full)
        during.setattr(updater.shutil, "disk_usage", lambda path: types.SimpleNamespace(free=4096))
        with pytest.raises(updater.DiskFull):
            copy.world.check()
    assert copy.is_a_copy()
    assert copy.world.check().installed.name == "v0.2.0" and not copy.is_a_copy()
    assert page.read_text() == "not in an installer\n"
    assert git(copy.tree, "status", "--porcelain", "--untracked-files=no") == ""


def test_what_a_cut_left_in_the_systems_cache_reaches_the_disk_before_head(copy, monkeypatch):
    real, flushed = updater._git_bytes, []

    def cut(args, *rest, **how):
        done = real(args, *rest, **how)
        if "checkout-index" in args:
            raise updater.UpdateError("cut")
        return done
    with monkeypatch.context() as during:
        during.setattr(updater, "_git_bytes", cut)
        assert copy.world.check() is None
    monkeypatch.setattr(updater, "_flush", lambda tree, names: flushed.extend(names))
    assert copy.world.check().installed.name == "v0.2.0"
    assert "docs/read me.md" in flushed


def test_a_git_that_is_a_file_is_no_repository_of_the_copys(copy, tmp_path):
    """It names one elsewhere: a broken one stopped every check, and a sound
    one, somebody's own, would have been taken for the copy's."""
    git(tmp_path, "init", "-q", "theirs")
    theirs = tmp_path / "theirs" / ".git"
    was = {name: (theirs / name).read_bytes() for name in ("config", "HEAD")}
    (copy.tree / ".git").write_text(f"gitdir: {theirs}\n")
    assert copy.world.check().installed.name == "v0.2.0" and not copy.is_a_copy()
    assert (copy.tree / ".git").is_dir()
    assert {name: (theirs / name).read_bytes() for name in was} == was


def test_a_copy_the_system_would_not_have_changed_says_why_in_the_log(copy, monkeypatch, caplog):
    def refused(trouble, words):
        def unlink(self, missing_ok=False):
            raise OSError(trouble, words, str(self))
        with monkeypatch.context() as during:
            during.setattr(Path, "unlink", unlink)
            return copy.world.check()
    assert refused(errno.EACCES, "Access is denied") is None
    said = caplog.records[-1].getMessage()
    assert "could not be made a checkout" in said and "Access is denied" in said
    with pytest.raises(updater.DiskFull):
        refused(errno.ENOSPC, "There is not enough space on the disk")
    assert copy.world.check().installed.name == "v0.2.0" and not copy.is_a_copy()


def test_a_copy_behind_two_rotations_takes_them_one_by_one_and_no_dropped_keys_release(copy):
    world, b, c = copy.world, Key(), Key()
    for name, signers, key in (("v0.3.0", None, None), ("v0.4.0", [b], None), ("v0.5.0", [c], b), ("v0.6.0", None, c)):
        world.tag(name, world.commit(f"{name}\n", signers=signers, version=name[1:]), key=key)
    last = git(world.seed, "rev-parse", "HEAD")
    world.tag("v0.7.0", world.commit("a thief's\n", version="0.7.0"))
    took, survey = [], world.check()
    assert survey.installed.name == "v0.2.0" and world.head() == copy.release
    while survey.offered:
        took.append(survey.offered.name)
        assert updater.perform_update(Services(), {})[0] is True
        survey = world.check()
    assert took == ["v0.4.0", "v0.5.0", "v0.6.0"] and world.head() == last


def test_what_differs_in_a_copy_is_kept_and_set_aside_by_the_next_update(copy):
    code = copy.tree / "desktop" / "build_common.py"
    code.write_text(patched := code.read_text() + "# patched by hand\n")
    assert copy.world.check().installed.name == "v0.2.0"
    assert code.read_text() == patched
    copy.world.tag("v0.3.0", copy.world.commit("v3\n", version="0.3.0"))
    _, release, error, set_aside = copy.world.update()
    assert (release.name, error) == ("v0.3.0", None) and "patched by hand" in set_aside.read_text()


def test_a_copy_nobody_installed_is_left_alone(copy, tmp_path):
    import shutil
    elsewhere = tmp_path / "unpacked"
    shutil.copytree(copy.tree, elsewhere)
    assert copy.world.check(elsewhere) is None and not (elsewhere / ".git").exists()


# ── what a power cut leaves of .git ───────────────────────────────────────

def _ruin(git_dir, names, left):
    """The files `names` (a folder: all in it) as a power cut leaves one not
    yet on the disk: empty, or its length in zeroes."""
    for name in names:
        for file in [git_dir / name] if (git_dir / name).is_file() else sorted((git_dir / name).rglob("*")):
            if file.is_file():
                file.chmod(0o600)
                file.write_bytes(bytes(file.stat().st_size) if left == "zeroes" else b"")


PROBE = updater.PROBE_DIR


@pytest.mark.parametrize("left", ["empty", "zeroes"])
@pytest.mark.parametrize("names", [["index"], ["HEAD"], ["config"], ["refs/heads/main"], ["HEAD", "config", "index"],
                                   [f"{PROBE}/objects"], [f"{PROBE}/refs"], [f"{PROBE}/shallow"]], ids=" ".join)
def test_a_checkout_git_can_no_longer_read_is_mended_and_updated(copy, names, left):
    """It took no release again, and the window named the internet connection."""
    world = copy.world
    assert world.check().installed.name == "v0.2.0"
    world.tag("v0.3.0", world.commit("v3\n", version="0.3.0"))
    assert world.check().offered.name == "v0.3.0"
    _ruin(copy.tree / ".git", names, left)
    assert world.check().offered.name == "v0.3.0" and world.head() == copy.release
    assert git(copy.tree, "status", "--porcelain", "--untracked-files=no") == ""
    old, release, error, set_aside = world.update()
    assert (old, release.name, error, set_aside) == (copy.release, "v0.3.0", None, None)
    assert git(copy.tree, "symbolic-ref", "HEAD") == "refs/heads/main"


def test_an_origin_of_the_owners_own_outlives_a_new_head(copy):
    copy.world.check()
    own = copy.world.origin.with_name("own.git")
    copy.world.origin.rename(own)
    git(copy.tree, "remote", "set-url", "origin", str(own))
    _ruin(copy.tree / ".git", ["HEAD"], "zeroes")
    assert copy.world.check().installed.name == "v0.2.0"
    assert git(copy.tree, "remote", "get-url", "origin") == str(own)


def test_an_edit_outlives_a_new_index(copy):
    copy.world.check()
    (copy.tree / "app.txt").write_text("mine\n")
    _ruin(copy.tree / ".git", ["index"], "zeroes")
    assert copy.world.check().installed.name == "v0.2.0"
    assert (copy.tree / "app.txt").read_text() == "mine\n"
    assert git(copy.tree, "status", "--porcelain", "--untracked-files=no") == "M app.txt"


def test_a_checkout_that_lost_its_release_too_is_told_so_and_not_guessed_at(copy):
    copy.world.check()
    lost = ["refs/heads/main", f"{updater.RELEASE_REFS}v0.2.0"]
    _ruin(copy.tree / ".git", lost, "zeroes")
    for _ in range(2):
        with pytest.raises(updater.RecordsDamaged) as said:
            copy.world.check()
        assert str(said.value) == updater.RECORDS_DAMAGED and "internet" not in str(said.value)
    assert updater._rev("HEAD") is None and (copy.tree / "app.txt").read_text() == "v2\n"


def test_a_tree_whose_move_was_cut_is_given_no_release_by_its_files(copy):
    """They are of two versions; the one it states is a guess."""
    copy.world.check()
    git_dir = copy.tree / ".git"
    updater._write_mark(git_dir / updater.MOVE_MARK, copy.release, copy.release, "v0.2.0")
    _ruin(git_dir, ["refs/heads/main"], "zeroes")
    copy.world.check()
    assert updater._rev("HEAD") is None and updater.tree_cut()


def test_a_working_tree_is_its_owners_to_mend(world):
    git_dir = world.working / ".git"
    _ruin(git_dir, ["index", "config"], "zeroes")
    assert world.check(world.working) is None
    assert not any((git_dir / "config").read_bytes()) and not any((git_dir / "index").read_bytes())


@pytest.mark.parametrize("left", ["empty", "zeroes"])
@pytest.mark.parametrize("name", ["HEAD", "index", "config", "objects"])
def test_a_copys_repository_a_cut_damaged_is_begun_again(copy, monkeypatch, name, left):
    with monkeypatch.context() as during:
        def cut(*args):
            raise updater.UpdateError("the power went")
        during.setattr(updater, "_flush", cut)
        assert copy.world.check() is None and copy.is_a_copy()
    _ruin(copy.tree / ".git", [name], left)
    assert copy.world.check().installed.name == "v0.2.0" and not copy.is_a_copy()


def test_an_index_made_anew_is_on_the_disk(copy, monkeypatch):
    """The refresh writes it whole once more, and the next power cut left
    that one empty."""
    written, real = [], updater._git_bytes

    def noted(args, *rest, **how):
        if args[0] in ("read-tree", "update-index"):
            written.append((args[0], how.get("flushed")))
        return real(args, *rest, **how)
    monkeypatch.setattr(updater, "_git_bytes", noted)
    copy.world.check()
    assert written == [("read-tree", True), ("update-index", True)]


# ── a junction of the person's in the tree ────────────────────────────────

@pytest.fixture
def led_away(copy, monkeypatch):
    """docs, a folder of the release, and backend/mine, none of it, lead out
    of the tree to a person's own. A link to every other git, which parts it
    by itself; MinGit sees a folder there and goes in."""
    theirs = copy.world.tmp / "theirs"
    theirs.mkdir()
    for name in ("read me.md", "keep.txt"):
        (theirs / name).write_text("a person's\n")
    (copy.tree / "backend").mkdir()
    (copy.tree / "backend" / "gone.py").write_text("of the copy alone\n")
    for link in ("docs", "backend/mine"):
        (copy.tree / link).symlink_to(theirs)
    real, listed = updater._git_bytes, updater._listed

    def goes_in(args, cwd):
        found = listed(args, cwd)
        return [name.replace("backend/mine", "backend/mine/keep.txt") for name in found]

    def lays(args, *rest, **how):
        if args[0] in ("checkout-index", "reset", "checkout"):
            assert not (copy.tree / "docs").is_symlink()
        return real(args, *rest, **how)
    monkeypatch.setattr(updater, "_listed", goes_in)
    monkeypatch.setattr(updater, "_git_bytes", lays)
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(Path, "is_junction", Path.is_symlink, raising=False)
    return theirs


@pytest.mark.parametrize("road", ["the look", "an update", "a cut update", "a first checkout"])
def test_what_a_junction_leads_to_is_no_file_of_the_trees(copy, led_away, monkeypatch, caplog, road):
    """Git's files were laid over the person's of the same names, and what a
    first checkout clears took the others (until 2026-12-26)."""
    world, docs = copy.world, copy.tree / "docs"
    caplog.set_level("INFO", "desktop.updater")
    if road == "a first checkout":
        monkeypatch.setattr(updater, "installer_version", lambda: (0, 2, 0))
        (copy.tree / ".sautium_build").unlink()
        git(copy.tree, "init", "-q")
        git(copy.tree, "config", "remote.origin.url", str(world.origin))
        assert updater.install_release(str(copy.tree), str(copy.tree / "desktop" / "release_signers"))
        assert not (copy.tree / "backend" / "gone.py").exists()
        assert "backend/gone.py" in caplog.text and "keep.txt" not in caplog.text
    else:
        assert world.check().installed.name == "v0.2.0"
    if "update" in road:
        (docs / "read me.md").unlink()
        docs.rmdir()
        docs.symlink_to(led_away)
        (world.seed / "docs" / "read me.md").write_text("the next release's\n")
        git(world.seed, "add", "docs")
        tip = world.commit("v3\n", version="0.3.0")
        world.tag("v0.3.0", tip)
        if road == "an update":
            assert world.update()[1].name == "v0.3.0"
        else:
            world.check()
            updater._write_mark(copy.tree / ".git" / updater.MOVE_MARK, copy.release, tip, "v0.3.0")
            assert updater.settle() == tip
    assert docs.is_dir() and not docs.is_symlink() and (docs / "read me.md").exists()
    assert {p.name: p.read_text() for p in led_away.iterdir()} == {"read me.md": "a person's\n",
                                                                  "keep.txt": "a person's\n"}
    assert (copy.tree / "backend" / "mine").is_symlink()
