"""The maintainer's release script (scripts/release.py): it signs a tag only
for a pushed commit of main, a new and higher version the tree itself states,
a key list that parses whole and a history launchers can follow; it verifies
the result with the launcher's own verifier against the list installed
launchers hold, deletes a tag that fails, and never pushes. Real `git tag -s`
through real ssh-keygen with throwaway keys, a bare origin."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release.py"

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="no ssh-keygen")


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check,
                          capture_output=True, text=True).stdout.strip()


class Stand:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.keys = {}
        self.origin = tmp_path / "origin.git"
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.repo = tmp_path / "maint"
        git(tmp_path, "clone", "-q", str(self.origin), str(self.repo))
        git(self.repo, "config", "gpg.format", "ssh")
        self.use_key("daily")
        self.commit("0.1.1", signers=["daily"])

    def key(self, name) -> Path:
        if name not in self.keys:
            path = self.tmp / f"key-{name}"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(path)],
                           check=True)
            self.keys[name] = path
        return self.keys[name]

    def line(self, name, namespaces="git") -> str:
        kind, b64 = Path(f"{self.key(name)}.pub").read_text().split()[:2]
        return f'{name} namespaces="{namespaces}" {kind} {b64}'

    def use_key(self, name):
        git(self.repo, "config", "user.signingkey", str(self.key(name)))

    def commit(self, version, signers=None, raw_signers=None, push=True) -> str:
        (self.repo / "desktop").mkdir(exist_ok=True)
        (self.repo / "desktop" / "build_common.py").write_text(
            f'VERSION = "{version}"\nPAYLOAD_ROOTS = ("backend", "desktop", "mcp")\n')
        if signers is not None or raw_signers is not None:
            text = raw_signers if raw_signers is not None else "".join(self.line(n) + "\n" for n in signers)
            (self.repo / "desktop" / "release_signers").write_text(text)
        (self.repo / "app.txt").write_text(f"{version} {len(git(self.repo, 'log', '--oneline', check=False))}\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", version)
        if push:
            git(self.repo, "push", "-q", "-f", "origin", "HEAD:main")
        return git(self.repo, "rev-parse", "HEAD")

    def run(self, *args, typed=None, images=False):
        # The stand's tree names no image a box may pull, and says so as the
        # maintainer would; the tests of what a release names pass images=True
        if args[0] == "tag" and not images:
            args = (*args, "--no-images")
        return subprocess.run([sys.executable, str(SCRIPT), *args, "--repo", str(self.repo)],
                              capture_output=True, text=True, input=typed)

    def release(self, version, *flags):
        """Tag and push, as the maintainer does."""
        result = self.run("tag", version, *flags)
        assert result.returncode == 0, result.stdout + result.stderr
        git(self.repo, "push", "-q", "origin", f"refs/tags/v{version}")
        return result


@pytest.fixture
def stand(tmp_path, monkeypatch):
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(key, value)
    return Stand(tmp_path)


def remote_tags(stand):
    return git(stand.repo, "ls-remote", "--tags", "origin")


def test_the_floor_is_signed_verified_and_never_pushed(stand):
    tip = stand.commit("0.2.0")
    result = stand.run("tag", "0.2.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "is the floor" in result.stdout
    assert f"push origin refs/tags/v0.2.0" in result.stdout
    assert git(stand.repo, "rev-parse", "v0.2.0^{commit}") == tip
    assert git(stand.repo, "cat-file", "-t", "v0.2.0") == "tag"
    assert remote_tags(stand) == ""


def test_a_commit_not_on_origin_main_is_refused(stand):
    stand.commit("0.2.0", push=False)
    result = stand.run("tag", "0.2.0", "--commit", "HEAD")
    assert result.returncode != 0 and "not on origin/main" in result.stderr
    assert git(stand.repo, "tag") == ""


def test_a_version_not_above_the_last_signed_release_is_refused(stand):
    stand.commit("0.3.0")
    stand.release("0.3.0")
    stand.commit("0.2.0")
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "not above v0.3.0, the last signed release" in result.stderr


def test_an_unsigned_tag_above_blocks_nothing(stand):
    stand.commit("0.2.0")
    git(stand.repo, "tag", "v99.0.0")
    git(stand.repo, "push", "-q", "origin", "refs/tags/v99.0.0")
    git(stand.repo, "tag", "-d", "v99.0.0")
    assert stand.run("tag", "0.2.0").returncode == 0


def test_a_name_origin_already_has_is_refused(stand):
    stand.commit("0.2.0")
    git(stand.repo, "tag", "v0.2.0")
    git(stand.repo, "push", "-q", "origin", "refs/tags/v0.2.0")
    git(stand.repo, "tag", "-d", "v0.2.0")
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "origin already has a tag v0.2.0" in result.stderr


def test_the_floors_version_is_refused(stand):
    result = stand.run("tag", "0.1.1")
    assert result.returncode != 0 and "not above v0.1.1" in result.stderr


def test_the_default_commit_is_this_checkouts_head_not_origins_tip(stand, tmp_path):
    mine = stand.commit("0.2.0")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(stand.origin), str(other))
    (other / "app.txt").write_text("a push nobody meant\n")
    git(other, "commit", "-qam", "docs: typo")
    git(other, "push", "-q", "origin", "HEAD:main")
    result = stand.run("tag", "0.2.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(stand.repo, "rev-parse", "v0.2.0^{commit}") == mine


def test_a_head_not_pushed_is_refused(stand):
    stand.commit("0.2.0", push=False)
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "not on origin/main" in result.stderr


def test_the_commits_the_release_carries_are_shown(stand):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    stand.commit("0.2.9")
    stand.commit("0.3.0")
    result = stand.run("tag", "0.3.0")
    assert "carries 2 commit(s) since v0.2.0" in result.stdout
    assert " 0.2.9" in result.stdout and " 0.3.0" in result.stdout


def test_a_change_to_the_key_list_needs_its_flag(stand):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    stand.commit("0.3.0", signers=["daily", "pusher"])     # one key line more, on a commit of main
    result = stand.run("tag", "0.3.0")
    assert result.returncode != 0 and "--list-change" in result.stderr
    assert "pusher  ssh-ed25519  SHA256:" in result.stdout
    assert git(stand.repo, "tag", "-l", "v0.3.0") == ""
    assert stand.run("tag", "0.3.0", "--list-change").returncode == 0


def test_a_list_with_no_key_for_git_is_refused(stand):
    stand.commit("0.2.0", raw_signers=stand.line("daily").replace('namespaces="git"', 'namespaces="sautium-file"'))
    result = stand.run("tag", "0.2.0", "--list-change")
    assert result.returncode != 0 and "0 for `git`" in result.stderr


def _push_tag_object(stand, name, commit, key=None):
    """A tag pushed by someone else: unsigned annotated, or signed by `key`."""
    args = ["tag", "-a", "-m", "x", name, commit]
    if key:
        args = ["-c", f"user.signingkey={stand.key(key)}", "tag", "-s", "-m", "x", name, commit]
    git(stand.repo, *args)
    git(stand.repo, "push", "-q", "origin", f"refs/tags/{name}")
    git(stand.repo, "tag", "-d", name)


def test_an_unsigned_tag_below_the_floor_breaks_nothing(stand):
    tip = stand.commit("0.2.0")
    _push_tag_object(stand, "v0.1.2", tip)
    result = stand.run("tag", "0.2.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "v0.1.2: not in the release chain" in result.stdout


def test_a_pushers_own_signed_tag_cannot_root_the_chain(stand):
    stand.commit("0.1.2", signers=["daily", "pusher"])     # a pushed commit lists the pusher's key too
    _push_tag_object(stand, "v0.1.2", "HEAD", key="pusher")
    stand.commit("0.2.0", signers=["daily"])
    stand.release("0.2.0", "--list-change")
    assert stand.run("verify", "0.2.0").returncode == 0
    impostor = stand.run("verify", "0.1.2")
    assert impostor.returncode != 0 and "not in the release chain" in impostor.stderr


def test_a_version_the_tree_does_not_state_is_refused(stand):
    stand.commit("0.1.1")
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "VERSION = '0.1.1', not '0.2.0'" in result.stderr


def test_a_key_list_with_a_broken_line_is_refused(stand):
    stand.commit("0.2.0", raw_signers=stand.line("daily") + "\nrecovery cert-authority ssh-ed25519 AAAA\n")
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "2 key line(s), 1 of them valid" in result.stderr


def test_an_empty_key_list_is_refused(stand):
    stand.commit("0.2.0", raw_signers="")
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "0 key line(s)" in result.stderr


def test_a_key_launchers_do_not_hold_is_refused_before_it_signs(stand):
    stand.commit("0.2.0")
    stand.use_key("stranger")
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "not one of the keys above" in result.stderr
    assert "Signing" not in result.stdout and git(stand.repo, "tag") == ""


def test_the_next_release_is_verified_against_the_list_the_last_one_carries(stand):
    stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    stand.commit("0.3.0", signers=["recovery", "new"])     # rotates the daily key out
    stand.use_key("recovery")
    result = stand.release("0.3.0", "--list-change")
    assert "Last signed release: v0.2.0" in result.stdout

    stand.commit("0.4.0")
    stand.use_key("daily")
    refused = stand.run("tag", "0.4.0")                    # the daily key is rotated out
    assert refused.returncode != 0 and "not one of the keys above" in refused.stderr
    stand.use_key("new")
    assert stand.run("tag", "0.4.0").returncode == 0


def test_a_release_whose_own_list_drops_its_signer_is_refused_before_it_signs(stand):
    """A rotation signed by the key it drops leaves every installer built
    from it unable to verify anything."""
    stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    stand.commit("0.3.0", signers=["recovery", "new"])     # drops the daily key, which would sign it
    result = stand.run("tag", "0.3.0", "--list-change")
    assert result.returncode != 0
    assert "does not hold for `git`" in result.stderr and "Sign a rotation with a key the new list keeps" \
        in result.stderr
    assert "SHA256:" in result.stderr and "Signing" not in result.stdout
    assert git(stand.repo, "tag", "-l", "v0.3.0") == ""


def test_the_signing_key_is_read_from_a_private_key_without_its_pub(stand):
    stand.commit("0.2.0")
    Path(f"{stand.key('daily')}.pub").unlink()                # ssh-keygen -y derives it
    assert stand.run("tag", "0.2.0").returncode == 0


# ── the chain is the launchers' ───────────────────────────────────────────

def test_a_stolen_keys_tag_above_a_rotation_is_not_in_the_chain(stand):
    stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    stand.commit("0.3.0", signers=["recovery", "new"])
    stand.use_key("recovery")
    stand.release("0.3.0", "--list-change")
    stand.commit("0.4.0", push=True)
    _push_tag_object(stand, "v0.4.0", "HEAD", key="daily")
    result = stand.run("verify", "0.4.0")
    assert result.returncode != 0 and "v0.4.0: not in the release chain" in result.stdout


def test_a_fork_blocks_the_next_release_until_its_tag_is_gone(stand):
    floor = stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    stand.commit("0.3.0")
    stand.release("0.3.0")
    git(stand.repo, "checkout", "-q", "--detach", floor)
    stand.commit("0.2.5", push=False)
    _push_tag_object(stand, "v0.2.5", "HEAD", key="daily")     # a second signed continuation of v0.2.0
    git(stand.repo, "checkout", "-q", "main")
    stand.commit("0.4.0")
    result = stand.run("tag", "0.4.0")
    assert result.returncode != 0 and "the release chain forks at v0.2.0" in result.stderr
    assert stand.run("verify", "0.3.0").returncode != 0            # launchers at v0.2.0 take neither
    git(stand.repo, "push", "-q", "origin", ":refs/tags/v0.2.5")
    assert stand.run("tag", "0.4.0").returncode == 0


# ── a new root: every key lost ────────────────────────────────────────────

def _new_root(stand):
    stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    stand.commit("0.3.0", signers=["daily2", "recovery2"])
    stand.use_key("daily2")


def test_new_keys_without_new_root_are_refused(stand):
    _new_root(stand)
    result = stand.run("tag", "0.3.0", "--list-change")
    assert result.returncode != 0 and "not one of the keys above" in result.stderr


def test_a_new_root_needs_its_confirmation_typed(stand):
    _new_root(stand)
    floor = git(stand.repo, "config", "--get", "sautium.releaseFloor")
    for typed in (None, "yes\n", "new root v0.3\n", "not new root v0.3.0\n"):
        result = stand.run("tag", "0.3.0", "--new-root", typed=typed)
        assert result.returncode != 0 and "not confirmed — nothing was signed" in result.stderr
        assert "stays on the release it has" in result.stdout and "daily2" in result.stdout
    assert git(stand.repo, "tag") == "v0.2.0"
    assert git(stand.repo, "config", "--get", "sautium.releaseFloor") == floor


def test_a_new_root_becomes_the_floor_and_prints_the_notice(stand):
    _new_root(stand)
    root = stand.commit("0.3.0", signers=["daily2", "recovery2"])
    result = stand.run("tag", "0.3.0", "--new-root", typed="new root v0.3.0\n")
    assert result.returncode == 0, result.stdout + result.stderr
    oid = git(stand.repo, "rev-parse", "refs/tags/v0.3.0")
    assert git(stand.repo, "config", "--get", "sautium.releaseFloor") == oid
    assert "starts a new chain of signed releases" in result.stdout and oid in result.stdout
    git(stand.repo, "push", "-q", "origin", "refs/tags/v0.3.0")
    assert stand.run("verify", "0.3.0", "--commit", root).returncode == 0
    old = stand.run("verify", "0.2.0")
    assert old.returncode != 0 and "not in the release chain" in old.stderr
    stand.commit("0.4.0")
    assert stand.run("tag", "0.4.0").returncode == 0                # the new chain goes on
    stand.use_key("daily")
    assert stand.run("tag", "0.4.0").returncode != 0


def test_release_publish_accepts_a_new_roots_installers(stand, tmp_path):
    _new_root(stand)
    stand.run("tag", "0.3.0", "--new-root", typed="new root v0.3.0\n")
    git(stand.repo, "push", "-q", "origin", "refs/tags/v0.3.0")
    installer = tmp_path / "Sautium-0.3.0-x64.exe"
    installer.write_bytes(b"an installer")
    # The tree the installers were built from carries the script and the
    # launcher's verifier; here they stand beside the stand's tracked files.
    (stand.repo / "scripts").mkdir()
    shutil.copy2(SCRIPT, stand.repo / "scripts" / "release.py")
    (stand.repo / "desktop" / "p2p").mkdir()
    for name in ("__init__.py", "p2p/__init__.py", "p2p/addrs.py", "proxies.py", "updater.py", "release_verify.py",
                 "release_images.py"):
        shutil.copy2(SCRIPT.parent.parent / "desktop" / name, stand.repo / "desktop" / name)
    publish = SCRIPT.parent / "release-publish.sh"
    result = subprocess.run(["bash", str(publish), "--tree", str(stand.repo), "--dry-run", str(installer)],
                            capture_output=True, text=True, env={**os.environ, "PYTHON": sys.executable,
                                                                  "DIST_DIR": str(tmp_path / "dist")})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "a real run stops here" not in result.stdout


def test_a_new_root_keeps_no_key_of_the_old_list(stand):
    """Review round 1: a "new root" signed by a key the old list still holds
    is an ordinary update for launchers, whatever the notice says; a rewrite
    with the same keys likewise."""
    stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    stand.commit("0.3.0", signers=["recovery", "daily2"])
    stand.use_key("recovery")
    result = stand.run("tag", "0.3.0", "--new-root", typed="new root v0.3.0\n")
    assert result.returncode != 0 and "not a new root" in result.stderr and "still on v0.2.0's list" in result.stderr
    assert "--list-change" in result.stderr
    git(stand.repo, "checkout", "-q", "--orphan", "rewritten")
    stand.commit("0.3.1", signers=["daily", "recovery"])
    stand.use_key("daily")
    rewrite = stand.run("tag", "0.3.1", "--new-root", typed="new root v0.3.1\n").stderr
    assert "not a new root" in rewrite and "a rewrite with the same keys" in rewrite
    assert "--list-change" not in rewrite


def test_a_new_root_is_judged_against_the_old_chains_last_list(stand):
    """A key the old chain dropped may sign the new root; one its last list
    still holds may not, under whatever principal."""
    stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    stand.commit("0.3.0", signers=["recovery", "daily2"])     # drops the daily key
    stand.use_key("recovery")
    stand.release("0.3.0", "--list-change")
    kept = stand.line("daily2").replace("daily2 ", "renamed ", 1)
    stand.commit("0.4.0", raw_signers=stand.line("daily") + "\n" + kept + "\n")
    stand.use_key("daily")
    refused = stand.run("tag", "0.4.0", "--new-root", typed="new root v0.4.0\n")
    assert refused.returncode != 0 and "still on v0.3.0's list" in refused.stderr
    stand.commit("0.4.0", raw_signers=stand.line("daily") + "\n" + stand.line("fresh") + "\n")
    made = stand.run("tag", "0.4.0", "--new-root", typed="new root v0.4.0\n")
    assert made.returncode == 0, made.stdout + made.stderr


def test_the_fork_refusal_names_the_pair_at_the_cut(stand):
    floor = stand.commit("0.2.0", signers=["daily", "recovery"])
    stand.release("0.2.0", "--list-change")
    c3 = stand.commit("0.3.0")
    stand.release("0.3.0")
    stand.commit("0.4.0")
    stand.release("0.4.0")
    git(stand.repo, "checkout", "-q", "--detach", c3)
    stand.commit("0.4.5", push=False)
    _push_tag_object(stand, "v0.4.5", "HEAD", key="daily")           # beside v0.4.0, on v0.3.0
    git(stand.repo, "checkout", "-q", "--detach", floor)
    stand.commit("0.5.0", push=False)
    _push_tag_object(stand, "v0.5.0", "HEAD", key="daily")           # beside v0.3.0, on v0.2.0
    git(stand.repo, "checkout", "-q", "main")
    stand.commit("0.6.0")
    result = stand.run("tag", "0.6.0")
    assert result.returncode != 0 and "forks at v0.2.0: v0.5.0 and v0.3.0" in result.stderr


def test_a_new_root_is_above_the_old_chain(stand):
    _new_root(stand)
    stand.commit("0.2.0", signers=["daily2", "recovery2"])
    result = stand.run("tag", "0.2.0", "--new-root", typed="new root v0.2.0\n")
    assert result.returncode != 0 and "origin already has a tag v0.2.0" in result.stderr
    stand.commit("0.1.9", signers=["daily2", "recovery2"])
    result = stand.run("tag", "0.1.9", "--new-root", typed="new root v0.1.9\n")
    assert result.returncode != 0 and "not above v0.2.0, the old chain's last release" in result.stderr


# ── the installers' SHA256SUMS ────────────────────────────────────────────

def _sums(stand, tmp_path, signers_text):
    stand.commit("0.2.0", raw_signers=signers_text)
    sums = tmp_path / "SHA256SUMS.txt"
    sums.write_text("ab12  Sautium-0.2.0-x64.exe\n")
    return sums


def test_the_sums_are_signed_for_the_files_namespace_and_verify_with_ssh_keygen(stand, tmp_path):
    lines = stand.line("daily", "git,sautium-file") + "\n" + stand.line("recovery") + "\n"
    sums = _sums(stand, tmp_path, lines)
    result = stand.run("sign-file", str(sums))
    assert result.returncode == 0, result.stdout + result.stderr
    signers = stand.repo / "desktop" / "release_signers"
    verify = ["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", "daily", "-n", "sautium-file",
              "-s", f"{sums}.sig"]
    good = subprocess.run(verify, stdin=sums.open("rb"), capture_output=True, text=True)
    assert good.returncode == 0 and 'Good "sautium-file" signature for daily' in good.stdout, good.stderr
    as_git = subprocess.run(verify[:7] + ["git"] + verify[8:], stdin=sums.open("rb"), capture_output=True)
    assert as_git.returncode != 0                               # never a release's signature


def test_the_recovery_key_signs_no_sums(stand, tmp_path):
    lines = stand.line("daily", "git,sautium-file") + "\n" + stand.line("recovery") + "\n"
    sums = _sums(stand, tmp_path, lines)
    stand.use_key("recovery")
    result = stand.run("sign-file", str(sums))
    assert result.returncode != 0 and "does not hold for `sautium-file`" in result.stderr
    assert not Path(f"{sums}.sig").exists()


def test_a_release_off_the_last_ones_history_is_refused(stand):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    git(stand.repo, "checkout", "-q", "--orphan", "rewritten")
    stand.commit("0.3.0", signers=["daily"])
    result = stand.run("tag", "0.3.0")
    assert result.returncode != 0 and "does not descend from v0.2.0" in result.stderr


def test_verify_says_whether_launchers_take_a_release(stand):
    tip = stand.commit("0.2.0")
    stand.release("0.2.0")
    assert stand.run("verify", "0.2.0", "--commit", tip).returncode == 0
    wrong = stand.run("verify", "0.2.0", "--commit", "HEAD~1")
    assert wrong.returncode != 0 and "names" in wrong.stderr
    stand.commit("0.3.0")
    git(stand.repo, "tag", "-a", "-m", "unsigned", "v0.3.0")
    git(stand.repo, "push", "-q", "origin", "refs/tags/v0.3.0")
    unsigned = stand.run("verify", "0.3.0")
    assert unsigned.returncode != 0 and "not in the release chain" in unsigned.stderr


def test_a_signed_tag_off_the_chains_history_is_not_in_it(stand):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    git(stand.repo, "checkout", "-q", "--orphan", "elsewhere")
    stand.commit("0.3.0", signers=["daily"], push=False)
    _push_tag_object(stand, "v0.3.0", "HEAD", key="daily")
    result = stand.run("verify", "0.3.0")
    assert result.returncode != 0 and "does not descend from v0.2.0" in result.stdout


def test_git_verify_tag_runs_too_when_the_checkout_names_its_list(stand):
    stand.commit("0.2.0")
    git(stand.repo, "config", "gpg.ssh.allowedSignersFile", str(stand.repo / "desktop" / "release_signers"))
    result = stand.run("tag", "0.2.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Good "git" signature for daily' in result.stderr


def test_the_selftest_signs_with_the_configured_key_and_verifies_it(stand):
    result = stand.run("selftest")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK: signed by daily (ssh-ed25519)" in result.stdout
    assert git(stand.repo, "tag") == ""


def test_the_selftest_refuses_a_key_the_list_does_not_hold(stand):
    stand.use_key("stranger")
    result = stand.run("selftest")
    assert result.returncode != 0 and "not listed" in result.stderr


def test_the_floor_is_recorded_and_roots_the_chain(stand, tmp_path):
    """Round 2's F: a merge whose first parent is a history of the pusher's
    own, listing the pusher's key, cannot re-root the chain once the floor
    is recorded."""
    stand.commit("0.2.0")
    stand.release("0.2.0")
    floor = git(stand.repo, "config", "--get", "sautium.releaseFloor")
    assert floor == git(stand.repo, "rev-parse", "refs/tags/v0.2.0")
    main = git(stand.repo, "rev-parse", "HEAD")
    git(stand.repo, "checkout", "-q", "--orphan", "theirs")
    stand.commit("0.1.5", signers=["pusher"], push=False)
    _push_tag_object(stand, "v0.1.5", "HEAD", key="pusher")
    theirs = git(stand.repo, "rev-parse", "HEAD")
    tree = git(stand.repo, "rev-parse", f"{main}^{{tree}}")
    merge = git(stand.repo, "commit-tree", tree, "-p", theirs, "-p", main, "-m", "merge")
    git(stand.repo, "push", "-q", "-f", "origin", f"{merge}:refs/heads/main")
    git(stand.repo, "checkout", "-q", "-B", "main", merge)
    assert stand.run("verify", "0.2.0").returncode == 0
    impostor = stand.run("verify", "0.1.5")
    assert impostor.returncode != 0 and "not in the release chain" in impostor.stderr


def test_a_recorded_floor_gone_from_origin_never_makes_a_new_floor(stand):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    git(stand.repo, "push", "-q", "origin", ":refs/tags/v0.2.0")
    stand.commit("0.3.0")
    result = stand.run("tag", "0.3.0")
    assert result.returncode != 0 and "is not on origin" in result.stderr


def test_a_branch_named_like_the_tag_is_no_tag(stand):
    stand.commit("0.2.0")
    git(stand.repo, "push", "-q", "origin", "HEAD:refs/heads/refs/tags/v0.2.0")
    assert stand.run("tag", "0.2.0").returncode == 0


def test_the_derived_root_skips_an_empty_list_and_follows_the_first_parent(stand):
    """Without a recorded floor (an auditor's clone) the root is the first key
    list on origin/main's first-parent line; an empty file before it is none."""
    git(stand.repo, "checkout", "-q", "--orphan", "fresh")
    stand.commit("0.1.1", raw_signers="")
    stand.commit("0.2.0", signers=["daily"])
    stand.release("0.2.0", "--list-change")
    git(stand.repo, "config", "--unset", "sautium.releaseFloor")
    result = stand.run("verify", "0.2.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no floor recorded" in result.stdout


def test_verify_forgets_a_tag_deleted_from_origin(stand):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    stand.commit("0.3.0")
    stand.release("0.3.0")
    assert stand.run("verify", "0.3.0").returncode == 0
    git(stand.repo, "push", "-q", "origin", ":refs/tags/v0.3.0")
    gone = stand.run("verify", "0.3.0")
    assert gone.returncode != 0 and "not in the release chain" in gone.stderr


def test_a_floor_never_pushed_says_how_to_make_it_again(stand):
    stand.commit("0.2.0")
    assert stand.run("tag", "0.2.0").returncode == 0     # made, not pushed
    git(stand.repo, "tag", "-d", "v0.2.0")
    result = stand.run("tag", "0.2.0")
    assert result.returncode != 0 and "git config --unset sautium.releaseFloor" in result.stderr


# -- the node's images: what a release names, and what a registry is believed about ----------------

import hashlib  # noqa: E402
import http.server  # noqa: E402
import importlib.util  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import tarfile  # noqa: E402
import threading  # noqa: E402

from desktop import release_images  # noqa: E402

INPUTS = ["Dockerfile.mac", "agents/claude-code", "node_user.py", "requirements-ml.txt", "requirements.txt"]


def _script():
    spec = importlib.util.spec_from_file_location("sautium_release_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _blob(value) -> tuple:
    raw = value if isinstance(value, bytes) else json.dumps(value).encode()
    return "sha256:" + hashlib.sha256(raw).hexdigest(), raw


class _Served(http.server.BaseHTTPRequestHandler):
    """A registry as release.py meets one: manifests and blobs by digest,
    and whatever a hostile or broken one would answer instead."""
    blobs: dict = {}
    token = None            # a token an anonymous request must first fetch
    realm = None            # where the challenge sends for it (None: this host)
    moved: set = set()      # blobs answered with a redirect
    seen: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        cls = type(self)
        cls.seen.append((self.path, self.headers.get("Authorization")))
        host = self.headers["Host"]
        if self.path.startswith("/token"):
            return self._send(200, json.dumps({"token": cls.token}).encode())
        if self.path.startswith("/elsewhere/"):
            assert self.headers.get("Authorization") is None        # the token never follows a redirect
            return self._send(200, cls.blobs.get(self.path.rsplit("/", 1)[1], b"?"))
        kind, digest = self.path.split("/")[-2:]
        if cls.token and self.headers.get("Authorization") != f"Bearer {cls.token}":
            realm = cls.realm or f"http://{host}/token"
            self.send_response(401)
            self.send_header("WWW-Authenticate", f'Bearer realm="{realm}",service="{host}",scope="repository:x:pull"')
            self.end_headers()
            return None
        if digest in cls.moved:
            self.send_response(307)
            self.send_header("Location", f"http://{host}/elsewhere/{digest}")
            self.end_headers()
            return None
        if digest not in cls.blobs:
            return self._send(404, b"{}")
        return self._send(200, cls.blobs[digest])

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def registry():
    _Served.blobs, _Served.token, _Served.realm, _Served.moved, _Served.seen = {}, None, None, set(), []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Served)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_address[1]}/someone/sautium-node"
    server.shutdown()
    server.server_close()


def _publish(runtime, variant="m0-a0-s0", platforms=("amd64", "arm64"), labels=None, said_arch=None,
             claude_code="on-demand") -> tuple:
    """An index of one image per platform in the served registry: (its
    digest, the sizes of each platform's layers)."""
    entries, sizes = [], {}
    for n, arch in enumerate(platforms, 1):
        config, raw = _blob({"architecture": said_arch or arch, "os": "linux", "config": {"Labels": labels or {
            release_images.LABEL_RUNTIME: runtime, release_images.LABEL_VARIANT: variant,
            **({release_images.LABEL_CLAUDE_CODE: claude_code} if claude_code else {})}}})
        _Served.blobs[config] = raw
        layers = [{"digest": "sha256:" + f"{n}{k}" * 32, "size": 1000 * n + k} for k in range(1, 4)]
        manifest, raw = _blob({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                               "config": {"digest": config, "size": len(raw)}, "layers": layers})
        _Served.blobs[manifest] = raw
        entries.append({"digest": manifest, "platform": {"os": "linux", "architecture": arch}})
        sizes[arch] = sum(layer["size"] for layer in layers)
    index, raw = _blob({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                        "manifests": entries})
    _Served.blobs[index] = raw
    return index, sizes


GOMP = {"url": "https://vault.almalinux.org/8.10/BaseOS/Source/Packages/gcc-8.5.0-28.el8_10.alma.1.src.rpm",
        "sha256": "c9" * 32}
SNDFILE = {"url": "https://github.com/libsndfile/libsndfile/releases/download/1.2.2/libsndfile-1.2.2.tar.xz",
           "sha256": "37" * 32}
PNG_TEXT = {"url": "https://raw.githubusercontent.com/pnggroup/libpng/v1.6.43/LICENSE", "sha256": "73" * 32,
            "file": "libpng-1.6.43-LICENSE"}
MPG123 = {"url": "https://www.mpg123.de/download/mpg123-1.32.3.tar.bz2", "sha256": "2d" * 32}
OGG_TEXT = {"url": "https://raw.githubusercontent.com/xiph/ogg/v1.3.5/COPYING", "sha256": "d2" * 32,
            "file": "libogg-1.3.5-COPYING"}
CODEX_SOURCE = {"url": "https://github.com/openai/codex/archive/refs/tags/rust-v0.173.0.tar.gz", "sha256": "75" * 32}
LIBCAP_TEXT = {"url": "https://sources.debian.org/data/main/libc/libcap2/1:2.75-10+deb13u1/License",
               "sha256": "68" * 32, "file": "libcap-2.75-License"}
MUSL_TEXT = {"url": "https://sources.debian.org/data/main/m/musl/1.2.5-3/COPYRIGHT",
             "sha256": "f9" * 32, "file": "musl-1.2.5-COPYRIGHT"}
FFMPEG = {"url": "https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz", "sha256": "1a" * 32}
FPCALC_FFMPEG = {"url": "https://ffmpeg.org/releases/ffmpeg-4.4.9.tar.xz", "sha256": "c8" * 32}
CHROMAPRINT = {"url": "https://github.com/acoustid/chromaprint/releases/download/v1.5.1/chromaprint-1.5.1.tar.gz",
               "sha256": "a1" * 32}


def _built() -> list:
    """What the image's own stages built from source, as image_sources.py
    inventory lists it (each stage's own list): copyleft parts with their
    sources, a permissive one too."""
    return [{"name": "FFmpeg", "version": "9.1", "licence": "LGPL-2.1-or-later", "copyleft": True,
             "in": "ffmpeg, ffprobe", "source": FFMPEG},
            {"name": "Opus", "version": "1.6.1", "licence": "BSD-3-Clause", "copyleft": False,
             "in": "ffmpeg, ffprobe", "source": {"url": "https://downloads.xiph.org/releases/opus/opus-1.6.1.tar.gz",
                                                 "sha256": "6f" * 32}},
            {"name": "Chromaprint", "version": "1.5.1", "licence": "LGPL-2.1-or-later", "copyleft": True,
             "in": "fpcalc", "source": CHROMAPRINT},
            {"name": "FFmpeg", "version": "4.4.9", "licence": "LGPL-2.1-or-later", "copyleft": True,
             "in": "fpcalc", "source": FPCALC_FFMPEG}]


def _codex_libraries(arch) -> list:
    """The native files the Codex CLI's platform package carries, as
    image_sources.py inventory lists them: bubblewrap with its source and
    libcap and musl linked into it."""
    triple = {"amd64": "x86_64", "arm64": "aarch64"}[arch]
    return [{"file": f"vendor/{triple}-unknown-linux-musl/codex-resources/bwrap", "name": "bwrap",
             "project": "bubblewrap (as the Codex CLI builds it)", "licence": "LGPL-2.0-or-later", "copyleft": True,
             "version": "rust-v0.173.0", "source": CODEX_SOURCE,
             "static": [{"project": "libcap", "licence": "BSD-3-Clause OR GPL-2.0-only", "copyleft": False,
                         "version": "2.75", "licence_text": LIBCAP_TEXT},
                        {"project": "musl", "licence": "MIT", "copyleft": False,
                         "version": "1.2.5", "licence_text": MUSL_TEXT}]}]


def _wheel_libraries(arch, unknown=None) -> list:
    """The libraries a wheel carries, as image_sources.py inventory lists them."""
    libraries = [
        {"file": "scikit_learn.libs/libgomp-e985bcbb.so.1.0.0", "name": "libgomp.so.1.0.0", "project": "libgomp",
         "licence": "GPL-3.0-or-later WITH GCC-exception-3.1", "copyleft": True,
         "version": "8.5.0-28.el8_10.alma.1", "source": GOMP},
        {"file": f"_soundfile_data/libsndfile_{arch}.so", "name": "libsndfile.so.1", "project": "libsndfile",
         "licence": "LGPL-2.1-or-later", "copyleft": True, "version": "1.2.2", "source": SNDFILE,
         # what its build links into it: a copyleft part with its source, a permissive one with its text
         "static": [{"project": "mpg123 (libmpg123)", "licence": "LGPL-2.1-only", "copyleft": True,
                     "version": "1.32.3", "source": MPG123},
                    {"project": "libogg", "licence": "BSD-3-Clause", "copyleft": False, "version": "1.3.5",
                     "licence_text": OGG_TEXT}]},
        {"file": "torchvision.libs/libpng16.499f6a6c.so.16", "name": "libpng16.so.16", "project": "libpng",
         "licence": "libpng-2.0", "copyleft": False, "licence_text": PNG_TEXT},
        {"file": "pillow.libs/libjpeg-6dc8d115.so.62.4.0", "name": "libjpeg.so.62.4.0", "project": "libjpeg-turbo",
         "licence": "IJG AND BSD-3-Clause AND Zlib", "copyleft": False,
         "licence_file": "pillow-13.0.0.dist-info/licenses/LICENSE"}]
    if unknown:
        libraries.append({"file": "mystery.libs/libmystery-12345678.so.1", "name": "libmystery.so.1",
                          "unknown": unknown})
    return libraries


def _layer(files: dict) -> dict:
    """A gzip'd tar layer holding `files`, served by the registry."""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    digest, raw = _blob(packed.getvalue())
    _Served.blobs[digest] = raw
    return {"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": digest, "size": len(raw)}


def _publish_sources(image, runtime, variant, labels=None, bundled="held") -> tuple:
    """One artifact of an image's sources in the served registry: (its
    digest, the size of its layers). `bundled`: "held" — the package list
    names copyleft libraries its wheels and npm packages carry and /bundled/
    holds their sources; "short" — it lacks one; "static-short" — it lacks
    the one of a library linked into another; "npm-short" — it lacks the one
    of a library an npm package carries; "built-short" — the one of a part
    the image's stages built; "absent" — an artifact with no /bundled/ layer;
    "unidentified" — the libraries listed by name alone."""
    config, raw = _blob({"architecture": "amd64", "os": "linux", "config": {"Labels": labels or {
        "org.sautium.sources-of": image, release_images.LABEL_RUNTIME: runtime,
        release_images.LABEL_VARIANT: variant}}})
    _Served.blobs[config] = raw
    libraries = (["libgomp-e985bcbb.so.1.0.0"] if bundled == "unidentified" else _wheel_libraries("amd64"))
    packages = {"image": image, "variant": variant, "runtime": runtime, "platforms": {"amd64": {
        "python": [{"name": "scikit-learn", "version": "1.9.1", "licence": "BSD-3-Clause", "gpl": False,
                    "bundled": libraries}],
        "npm": [{"name": "@openai/codex", "version": "0.173.0-linux-x64", "licence": "Apache-2.0", "gpl": False,
                 "bundled": _codex_libraries("amd64")}],
        "built": _built()}}}
    fetched = [{"file": "gcc-8.5.0-28.el8_10.alma.1.src.rpm", **GOMP},
               {"file": "libsndfile-1.2.2.tar.xz", **SNDFILE},
               {"file": "mpg123-1.32.3.tar.bz2", **MPG123}][:{"short": 1, "static-short": 2}.get(bundled, 3)]
    if bundled != "npm-short":
        fetched.append({"file": "rust-v0.173.0.tar.gz", **CODEX_SOURCE})
    fetched += [{"file": "ffmpeg-9.1.tar.xz", **FFMPEG}, {"file": "ffmpeg-4.4.9.tar.xz", **FPCALC_FFMPEG},
                *([] if bundled == "built-short" else [{"file": "chromaprint-1.5.1.tar.gz", **CHROMAPRINT}])]
    big = [{"digest": "sha256:" + f"5{k}" * 32, "size": 700_000_000 + k} for k in range(1, 4)]
    layers = [*big[:2 if bundled == "absent" else 3],
              *([] if bundled == "absent" else [_layer({"bundled/fetched.json": json.dumps(fetched).encode()})]),
              _layer({"packages.json": json.dumps(packages).encode()})]
    manifest, raw = _blob({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                           "config": {"digest": config, "size": len(raw)}, "layers": layers})
    _Served.blobs[manifest] = raw
    return manifest, sum(layer["size"] for layer in layers)


KEY = "ab" * 32


def test_a_named_digest_is_read_as_a_stranger_reads_it_and_its_sizes_are_its_layers(registry):
    release = _script()
    index, sizes = _publish(KEY)
    assert release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0") == sizes
    assert sizes == {"amd64": 3006, "arm64": 6006}
    assert all(auth is None for _, auth in _Served.seen)             # nobody's credentials


def test_a_public_packages_anonymous_token_comes_from_the_registrys_own_host_only(registry):
    release = _script()
    index, sizes = _publish(KEY)
    _Served.token = "anonymous-123"
    assert release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0") == sizes
    _Served.realm = "http://127.0.0.1:1/token"                       # a challenge that points elsewhere
    with pytest.raises(release.Refused, match="asks for a sign-in this script does not make"):
        release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0")


def test_a_blobs_one_redirect_is_followed_without_the_token_and_checked_like_the_rest(registry):
    release = _script()
    index, sizes = _publish(KEY)
    _Served.token = "anonymous-123"
    configs = {json.loads(_Served.blobs[entry["digest"]])["config"]["digest"]
               for entry in json.loads(_Served.blobs[index])["manifests"]}
    _Served.moved = set(configs)
    assert release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0") == sizes
    assert sum(path.startswith("/elsewhere/") for path, _ in _Served.seen) == 2
    # what came from elsewhere is hashed like everything else
    one = next(iter(configs))
    _Served.blobs[one] = _Served.blobs[one] + b" "
    with pytest.raises(release.Refused, match="served other bytes"):
        release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0")
    # a manifest that redirects is not followed at all
    _Served.moved = {index}
    with pytest.raises(release.Refused, match="does not serve"):
        release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0")


@pytest.mark.parametrize("break_it, why", [
    (lambda index: _Served.blobs.__setitem__(index, _Served.blobs[index] + b"\n"), "served other bytes"),
    (lambda index: _Served.blobs.pop(index), "does not serve"),
    (lambda index: _Served.blobs.__setitem__(index, b"x" * (5 * 1024 * 1024)), "more than a manifest"),
], ids=["other bytes", "not there", "too large"])
def test_what_a_registry_serves_is_never_believed(registry, break_it, why):
    release = _script()
    index, _ = _publish(KEY)
    break_it(index)
    with pytest.raises(release.Refused, match=why):
        release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0")


@pytest.mark.parametrize("published, why", [
    (dict(platforms=("amd64",)), r"holds \['amd64'\], not \['amd64', 'arm64'\]"),
    (dict(platforms=("amd64", "arm64", "riscv64")), "holds"),
    (dict(variant="m1-a1-s1"), "is labelled 'm1-a1-s1'"),
    (dict(labels={"other": "label"}), "is labelled None"),
    (dict(said_arch="amd64"), "says it is linux/amd64"),
], ids=["one architecture", "a third", "another variant", "no labels", "the wrong architecture inside"])
def test_an_index_that_is_not_what_the_file_says_is_refused(registry, published, why):
    release = _script()
    index, _ = _publish(published.pop("runtime", KEY), **published)
    with pytest.raises(release.Refused, match=why):
        release.image_sizes(release.Registry(registry), index, KEY, "m0-a0-s0")


def test_an_attestation_in_the_index_is_not_an_image(registry):
    release = _script()
    index, _ = _publish(KEY)
    listed = json.loads(_Served.blobs[index])
    listed["manifests"].append({"digest": "sha256:" + "0" * 64, "platform": {"os": "unknown", "architecture": "unknown"}})
    other, raw = _blob(listed)
    _Served.blobs[other] = raw
    with pytest.raises(release.Refused, match="build without attestations"):
        release.image_sizes(release.Registry(registry), other, KEY, "m0-a0-s0")


def _name_images(stand, registry, version, *, move=None, entries=None, publish=True, sizes_off=0,
                 claude_code="on-demand", sources="published"):
    """A commit of the stand whose tree has the image's inputs and a list
    naming an image for each variant, published in the served registry with
    its sources beside it (`sources`: "published", "absent" from the list,
    "unserved" by the registry, "misnamed" — labelled for another image —,
    or one of _publish_sources' `bundled` cases: "short", "static-short",
    "npm-short", "built-short", "unbundled" (its "absent"), "unidentified")."""
    backend = stand.repo / "backend"
    (backend / "agents" / "claude-code").mkdir(parents=True, exist_ok=True)
    for path in INPUTS:
        target = backend / (path if "." in path else f"{path}/package.json")
        if not target.exists():
            target.write_text(path)
    git(stand.repo, "add", "backend")

    def object_id(path):
        return git(stand.repo, "write-tree", f"--prefix={path}/") if (stand.repo / path).is_dir() \
            else git(stand.repo, "rev-parse", f":{path}")
    key = release_images.runtime_key("backend", INPUTS, object_id)
    images = {}
    for variant in release_images.VARIANTS:
        index, sizes = (_publish(key, variant, claude_code=claude_code) if publish
                        else ("sha256:" + "9" * 64, {"amd64": 5, "arm64": 5}))
        images[variant] = {"digest": index, "bytes": {arch: size + sizes_off for arch, size in sizes.items()}}
        if sources == "published":
            images[variant]["sources"] = _publish_sources(index, key, variant)[0]
        elif sources == "unserved":
            images[variant]["sources"] = "sha256:" + "8" * 64
        elif sources == "misnamed":
            images[variant]["sources"] = _publish_sources("sha256:" + "7" * 64, key, variant)[0]
        elif sources in ("short", "static-short", "npm-short", "built-short", "unbundled", "unidentified"):
            images[variant]["sources"] = _publish_sources(
                index, key, variant, bundled={"unbundled": "absent"}.get(sources, sources))[0]
    listed = {"format": 1, "context": "backend", "dockerfile": "Dockerfile.mac", "inputs": INPUTS, "runtime": key,
              "registries": [registry], "images": images if entries is None else entries}
    (stand.repo / "desktop").mkdir(exist_ok=True)
    (stand.repo / "desktop" / "release_images.json").write_text(json.dumps(listed, indent=1) + "\n")
    if move:
        (backend / move).write_text("moved after the images were built")
    return stand.commit(version)


def test_a_release_whose_images_are_its_own_and_served_to_anyone_is_signed(stand, registry):
    stand.commit("0.2.0")
    stand.release("0.2.0")                                           # the floor, as the stand's tree is: no images
    _name_images(stand, registry, "0.3.0")
    # a registry on this machine is a lab's: a release's list is one every box reaches over HTTPS
    lab = stand.run("tag", "0.3.0", images=True)
    assert lab.returncode != 0 and "no box reaches over HTTPS" in lab.stderr
    result = stand.run("tag", "0.3.0", "--plain-http", images=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "as an anonymous request finds them" in result.stdout and "m1-a1-s1" in result.stdout
    checked = stand.run("images", "check", "--online")
    assert checked.returncode == 0 and "The images are this tree's" in checked.stdout


@pytest.mark.parametrize("how, why", [
    (dict(claude_code="baked"), "image says org.sautium.claude-code='baked': a published image never carries"),
    (dict(claude_code=None), "image says org.sautium.claude-code=None: a published image never carries"),
    (dict(sources="absent"), "names no sources for m0-a0-s0"),
    (dict(sources="unserved"), "does not serve sha256:88888888888"),
    (dict(sources="misnamed"), "are labelled for sha256:77777777777"),
    (dict(sources="short"), "/bundled/ layer lacks the sources of: amd64 scikit-learn 1.9.1: libsndfile.so.1 1.2.2"),
    (dict(sources="static-short"),
     "/bundled/ layer lacks the sources of: amd64 scikit-learn 1.9.1: mpg123 (libmpg123) 1.32.3"),
    (dict(sources="npm-short"),
     "/bundled/ layer lacks the sources of: amd64 @openai/codex 0.173.0-linux-x64: bwrap rust-v0.173.0"),
    (dict(sources="built-short"), "/bundled/ layer lacks the sources of: amd64 fpcalc: Chromaprint 1.5.1"),
    (dict(sources="unbundled"), "name copyleft libraries the image carries, and hold no /bundled/ layer"),
    (dict(sources="unidentified"), "list scikit-learn's libraries by name alone"),
    (dict(move="node_user.py"), "built for other inputs"),
    (dict(move="agents/claude-code/package-lock.json"), "built for other inputs"),
    (dict(entries={}), "names no image for m0-a0-s0, m0-a1-s0, m1-a0-s1, m1-a1-s1"),
    (dict(publish=False), "does not serve"),
    (dict(sizes_off=1), "and the file says"),
], ids=["Claude Code in the image", "an image that does not say", "no sources named", "sources nobody serves",
        "sources of another image", "a bundled library's source missing",
        "the source of a library linked into a bundled one missing",
        "the source of a library an npm package carries missing",
        "the source of a part the image's stages built missing", "sources with no /bundled/ layer",
        "sources made before the bundled libraries were identified", "an input moved", "a file added under an input", "no image named",
        "a digest nobody serves", "other sizes than the file's"])
def test_a_release_that_names_images_not_its_own_is_refused_before_it_is_signed(stand, registry, how, why):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    _name_images(stand, registry, "0.3.0", **how)
    result = stand.run("tag", "0.3.0", "--plain-http", images=True)
    assert result.returncode != 0 and why in result.stderr, result.stdout + result.stderr
    assert "refs/tags/v0.3.0" not in git(stand.repo, "for-each-ref")           # no touch spent, no tag made
    if "move" in how:
        assert how["move"].split("/")[0] in result.stderr and "--no-images" in result.stderr
        checked = stand.run("images", "check")
        assert checked.returncode == 1 and "The key moved" in checked.stdout and "images build" in checked.stdout
    if how.get("sources") == "absent":
        checked = stand.run("images", "check")
        assert checked.returncode == 1 and ("The file names no sources for: m0-a0-s0, m0-a1-s0, m1-a0-s1, m1-a1-s1."
                                            in checked.stdout)
    said = stand.run("tag", "0.3.0")
    if "move" in how or how.get("entries") == {}:
        # a list that names no image a box would pull: said in so many words, the release is signed — its boxes build
        assert said.returncode == 0 and "Boxes BUILD this release" in said.stdout
    else:
        # a list that names this tree's images is one a box WOULD pull from: saying "no images" does not make
        # a digest nobody serves harmless
        assert said.returncode != 0 and "names this tree's images" in said.stderr
        assert "refs/tags/v0.3.0" not in git(stand.repo, "for-each-ref")


def test_no_images_is_said_of_every_list_a_box_reads_as_naming_none(stand, registry):
    """A list a box cannot read is, to the box, a release with no image: it
    builds. Saying so signs it — the maintainer does not have to mend a list
    he means to leave unused."""
    stand.commit("0.2.0")
    stand.release("0.2.0")
    _name_images(stand, registry, "0.3.0")
    path = stand.repo / "desktop" / "release_images.json"
    listed = json.loads(path.read_text())
    listed["inputs"].append("gone.txt")                         # an input the tree does not have
    path.write_text(json.dumps(listed))
    stand.commit("0.3.0")
    refused = stand.run("tag", "0.3.0", "--plain-http", images=True)
    assert refused.returncode != 0 and "has no backend/gone.txt" in refused.stderr
    said = stand.run("tag", "0.3.0")
    assert said.returncode == 0 and "a box reads that as no image named" in said.stdout


def test_a_tree_with_no_image_list_is_a_release_that_must_say_so(stand):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    stand.commit("0.3.0")
    result = stand.run("tag", "0.3.0", images=True)
    assert result.returncode != 0 and "has no desktop/release_images.json" in result.stderr
    assert stand.run("images", "check").returncode == 1


def test_the_images_are_built_only_from_a_commit(stand, registry):
    stand.commit("0.2.0")
    stand.release("0.2.0")
    _name_images(stand, registry, "0.3.0")
    (stand.repo / "backend" / "node_user.py").write_text("edited and not committed")
    result = stand.run("images", "build")
    assert result.returncode != 0 and "commit them first" in result.stderr


# -- images build: the images without Claude Code, and their sources beside them ---------------------

UBUNTU_BASE = "ubuntu:22.04@sha256:" + "b0" * 32

FAKE_DOCKER = """#!{python}
import json, os, pathlib, shutil, sys
args = sys.argv[1:]
plan = json.loads(pathlib.Path(os.environ["FAKE_DOCKER_PLAN"]).read_text())
record = pathlib.Path(plan["record"])
with open(record / "calls.jsonl", "a") as f:
    f.write(json.dumps(args) + "\\n")
def value(flag):
    return args[args.index(flag) + 1]
labels = dict(v.split("=", 1) for f, v in zip(args, args[1:]) if f == "--label")
if "--output" in args:
    context, dest = pathlib.Path(args[-1]), value("--output").split("dest=")[1].split(",")[0]
    shutil.copyfile(context / "Dockerfile", record / "inventory.Dockerfile")
    shutil.copyfile(context / "bundled_libraries.json", record / "inventory.table.json")
    for platform in value("--platform").split(","):
        out = pathlib.Path(dest) / platform.replace("/", "_")
        (out / "apt" / "sources.list.d").mkdir(parents=True)
        (out / "apt" / "sources.list.d" / "pgdg.list").write_text("deb [signed-by=/k.gpg] https://pgdg/ jammy main")
        (out / "packages.json").write_text(json.dumps(plan["held"][platform.split("/")[1]]))
    sys.exit(0)
if "org.sautium.sources-of" in labels:
    shutil.copytree(args[-1], record / ("sources-" + labels["org.sautium.variant"]))
    digest = plan["sources"][labels["org.sautium.variant"]]
else:
    sys.stdin.buffer.read()
    digest = plan["images"][labels["org.sautium.variant"]]
pathlib.Path(value("--metadata-file")).write_text(json.dumps({"containerimage.digest": digest}))
"""


def _held(arch, npm_gpl=False, unknown=None) -> dict:
    """What a published image of `arch` holds, as image_sources.py inventory lists it."""
    ubuntu = [{"package": "lbzip2", "version": "2.5-2.3", "source": "lbzip2",
               "source_version": "2.5-2.3", "architecture": arch, "gpl": True},
              {"package": "libssl3", "version": "3.0.2-0ubuntu1.20", "source": "openssl",
               "source_version": "3.0.2-0ubuntu1.20", "architecture": arch, "gpl": False}]
    if arch == "arm64":
        # an architecture whose node met another version of a package: both versions' sources
        ubuntu.append({"package": "libgcc-s1", "version": "12.3.0-1ubuntu1~22.04.2", "source": "gcc-12",
                       "source_version": "12.3.0-1ubuntu1~22.04.2", "architecture": arch, "gpl": True})
    else:
        ubuntu.append({"package": "libgcc-s1", "version": "12.3.0-1ubuntu1~22.04.1", "source": "gcc-12",
                       "source_version": "12.3.0-1ubuntu1~22.04.1", "architecture": arch, "gpl": True})
    return {"architecture": arch, "runtimes": {"cpython": "3.11.18"}, "ubuntu": ubuntu,
            "python": [{"name": "mutagen", "version": "1.47.0", "licence": "GPL-2.0-or-later", "gpl": True},
                       {"name": "fastapi", "version": "0.115.0", "licence": "MIT", "gpl": False},
                       {"name": "scikit-learn", "version": "1.9.1", "licence": "BSD-3-Clause", "gpl": False,
                        "bundled": _wheel_libraries(arch, unknown if arch == "arm64" else None)}],
            "npm": [{"name": "@openai/codex", "version": "0.173.0", "licence": "Apache-2.0", "gpl": False},
                    {"name": "@openai/codex", "version": f"0.173.0-linux-{'x64' if arch == 'amd64' else 'arm64'}",
                     "licence": "Apache-2.0", "gpl": False, "bundled": _codex_libraries(arch)},
                    *([{"name": "left-pad-gpl", "version": "1.0.0", "licence": "GPL-3.0", "gpl": True}]
                      if npm_gpl else [])],
            "built": _built()}


def _build_stand(stand, registry, tmp_path, monkeypatch, npm_gpl=False, unknown=None):
    """A stand whose tree is ready for `images build`, a docker that does
    what buildx would and records what it was asked, and the registry
    already holding what that docker says it pushed."""
    stand.commit("0.2.0")
    stand.release("0.2.0")
    (stand.repo / "backend").mkdir(exist_ok=True)
    (stand.repo / "backend" / "Dockerfile.mac").write_text(f"# the image\nFROM {UBUNTU_BASE} AS os\nFROM os\n")
    _name_images(stand, registry, "0.3.0", entries={})
    key = json.loads((stand.repo / "desktop" / "release_images.json").read_text())["runtime"]
    images = {variant: _publish(key, variant)[0] for variant in release_images.VARIANTS}
    sources = {variant: _publish_sources(images[variant], key, variant)[0] for variant in release_images.VARIANTS}
    record = tmp_path / "record"
    record.mkdir()
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"record": str(record), "images": images, "sources": sources,
                                "held": {arch: _held(arch, npm_gpl, unknown) for arch in ("amd64", "arm64")}}))
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "docker").write_text(FAKE_DOCKER.replace("{python}", sys.executable))
    (tools / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_PLAN", str(plan))
    return key, images, sources, record


def test_images_build_publishes_each_image_without_claude_code_and_its_sources_beside_it(stand, registry, tmp_path,
                                                                                       monkeypatch):
    key, images, sources, record = _build_stand(stand, registry, tmp_path, monkeypatch)
    result = stand.run("images", "build", "--builder", "lab", "--registry", registry, "--plain-http")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in (record / "calls.jsonl").read_text().splitlines()]
    built = [c for c in calls if "-f" in c]
    assert len(built) == 4
    for call in built:
        # every published image without Claude Code: not a variant, an argument of every build
        assert "CLAUDE_CODE=0" in call and call[call.index("CLAUDE_CODE=0") - 1] == "--build-arg"
        # and each is told where its sources will be, for its notice: the reference they are pushed to
        variant = call[call.index("-t") + 1].rsplit(":", 1)[1].removesuffix(f"-{key[:12]}")
        named = f"SOURCES_REF={registry}:{variant}-{key[:12]}-sources"
        assert named in call and call[call.index(named) - 1] == "--build-arg"
    listed = [c for c in calls if "--output" in c]
    assert [c[c.index("--platform") + 1] for c in listed] == ["linux/amd64,linux/arm64"] * 4
    assert all(c[c.index("--output") + 1].endswith(",platform-split=true") for c in listed)
    assert (record / "inventory.Dockerfile").read_text().startswith(f"FROM {registry}@{images['m1-a1-s1']} AS image\n")
    # the libraries the wheels carry are identified in the image, by the table of this tree
    assert (record / "inventory.table.json").read_bytes() == (SCRIPT.parent / "bundled_libraries.json").read_bytes()
    pushed = [c for c in calls if "--push" in c and "-f" not in c]
    assert [c[c.index("-t") + 1] for c in pushed] == [f"{registry}:{v}-{key[:12]}-sources"
                                                      for v in release_images.VARIANTS]
    assert all(c[c.index("--platform") + 1] == "linux/amd64" for c in pushed)
    made = record / "sources-m1-a1-s1"
    # fetched in the image's own base, by the script that lists it
    assert (made / "Dockerfile").read_text().startswith(f"FROM {UBUNTU_BASE} AS fetch\n")
    assert (made / "image_sources.py").read_bytes() == (SCRIPT.parent / "image_sources.py").read_bytes()
    assert (made / "apt" / "sources.list.d" / "pgdg.list").exists()
    # the GPL and LGPL packages of every architecture, at each version met; the rest listed and not fetched
    assert json.loads((made / "ubuntu.json").read_text()) == [
        {"source": "gcc-12", "source_version": "12.3.0-1ubuntu1~22.04.1"},
        {"source": "gcc-12", "source_version": "12.3.0-1ubuntu1~22.04.2"},
        {"source": "lbzip2", "source_version": "2.5-2.3"}]
    assert json.loads((made / "pypi.json").read_text()) == [{"name": "mutagen", "version": "1.47.0"}]
    # the copyleft libraries' sources of both architectures, once each, and the licence texts no wheel carries
    # — and of what is linked statically into one of them: mpg123's source, libogg's text — and the sources of
    # the copyleft parts the image's stages built (FFmpeg twice, Chromaprint; Opus is BSD and its text is in it)
    assert json.loads((made / "bundled.json").read_text()) == [
        {**CHROMAPRINT, "file": "chromaprint-1.5.1.tar.gz"}, {**FPCALC_FFMPEG, "file": "ffmpeg-4.4.9.tar.xz"},
        {**FFMPEG, "file": "ffmpeg-9.1.tar.xz"},
        {**GOMP, "file": "gcc-8.5.0-28.el8_10.alma.1.src.rpm"}, {**SNDFILE, "file": "libsndfile-1.2.2.tar.xz"},
        {"url": LIBCAP_TEXT["url"], "sha256": LIBCAP_TEXT["sha256"], "file": "licences/libcap-2.75-License"},
        {"url": OGG_TEXT["url"], "sha256": OGG_TEXT["sha256"], "file": "licences/libogg-1.3.5-COPYING"},
        {"url": PNG_TEXT["url"], "sha256": PNG_TEXT["sha256"], "file": "licences/libpng-1.6.43-LICENSE"},
        {"url": MUSL_TEXT["url"], "sha256": MUSL_TEXT["sha256"], "file": "licences/musl-1.2.5-COPYRIGHT"},
        {**MPG123, "file": "mpg123-1.32.3.tar.bz2"}, {**CODEX_SOURCE, "file": "rust-v0.173.0.tar.gz"}]
    assert "COPY --link --from=bundled /sources/ /bundled/" in (made / "Dockerfile").read_text()
    # every fetching step keeps what it checked in the one cache of the builder's node, which outlives a failed run
    steps = [line for line in (made / "Dockerfile").read_text().splitlines() if "image_sources.py" in line]
    assert steps[0] == "COPY image_sources.py /usr/local/lib/image_sources.py"
    assert [line.split()[3] for line in steps[1:]] == ["ubuntu", "pypi", "bundled"]
    assert all(line.endswith(" /cache") for line in steps[1:])
    assert (made / "Dockerfile").read_text().count(
        "RUN --mount=type=cache,id=sautium-sources-sha256,target=/cache \\\n    python3 -I ") == 3
    assert ("10 libraries their wheels and npm packages carry and 8 parts its stages built (7 copyleft sources, "
            "4 licence texts)" in result.stdout)
    held = json.loads((made / "packages.json").read_text())
    assert (held["image"], held["variant"], held["runtime"]) == (images["m1-a1-s1"], "m1-a1-s1", key)
    assert sorted(held["platforms"]) == ["amd64", "arm64"] and len(held["platforms"]["arm64"]["ubuntu"]) == 3
    written = release_images.parse((stand.repo / "desktop" / "release_images.json").read_bytes())
    assert {v: e["sources"] for v, e in written["images"].items()} == sources
    assert {v: e["digest"] for v, e in written["images"].items()} == images
    git(stand.repo, "commit", "-qam", "the images")
    git(stand.repo, "push", "-q", "origin", "HEAD:main")
    checked = stand.run("images", "check", "--online", "--plain-http")
    assert checked.returncode == 0 and "sources 2100 MB" in checked.stdout, checked.stdout + checked.stderr


@pytest.mark.parametrize("unknown", ["no row of the table names it",
                                     "its version: the library names none the table can read"])
def test_a_library_the_table_does_not_identify_stops_the_build_by_name(stand, registry, tmp_path, monkeypatch,
                                                                       unknown):
    _build_stand(stand, registry, tmp_path, monkeypatch, unknown=unknown)
    before = (stand.repo / "desktop" / "release_images.json").read_bytes()
    result = stand.run("images", "build", "--builder", "lab", "--registry", registry, "--plain-http")
    assert result.returncode != 0, result.stdout
    assert ("m0-a0-s0 carries libraries bundled_libraries.json does not identify" in result.stderr
            and f"arm64 scikit-learn 1.9.1: mystery.libs/libmystery-12345678.so.1 (libmystery.so.1) — {unknown}"
            in result.stderr), result.stderr
    assert (stand.repo / "desktop" / "release_images.json").read_bytes() == before
    calls = [json.loads(line) for line in (tmp_path / "record" / "calls.jsonl").read_text().splitlines()]
    assert not [c for c in calls if "org.sautium.sources-of" in " ".join(c)]        # no sources pushed


def test_an_image_with_npm_packages_under_the_gpl_is_not_published_without_their_sources(stand, registry, tmp_path,
                                                                                        monkeypatch):
    _build_stand(stand, registry, tmp_path, monkeypatch, npm_gpl=True)
    before = (stand.repo / "desktop" / "release_images.json").read_bytes()
    result = stand.run("images", "build", "--builder", "lab", "--registry", registry, "--plain-http")
    assert result.returncode != 0 and "npm packages under the GPL or the LGPL (left-pad-gpl 1.0.0)" in result.stderr
    assert (stand.repo / "desktop" / "release_images.json").read_bytes() == before


# -- image_sources.py: what an image holds, and which of it is under the GPL or the LGPL -------------

def _sources_module():
    spec = importlib.util.spec_from_file_location("sautium_image_sources", SCRIPT.parent / "image_sources.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_ubuntu_package_is_marked_by_its_copyright_file_and_one_without_is_marked_too(tmp_path):
    sources = _sources_module()
    for package, text in (("ffmpeg", "License: GPL-2+\n"), ("libssl3", "License: Apache-2.0\n"),
                          ("libsndfile1", "GNU Lesser General Public License version 2.1"),
                          ("x265", "the GPLv2 or later")):
        (tmp_path / package).mkdir()
        (tmp_path / package / "copyright").write_text(text)
    lines = ["ii \tffmpeg\tffmpeg\t7:4.4.2-0ubuntu0.22.04.1\tffmpeg\t7:4.4.2-0ubuntu0.22.04.1\tamd64",
             "ii \tlibssl3\tlibssl3:amd64\t3.0.2-0ubuntu1.20\topenssl\t3.0.2-0ubuntu1.20\tamd64",
             "ii \tlibsndfile1\tlibsndfile1:amd64\t1.0.31-2ubuntu0.2\tlibsndfile\t1.0.31-2ubuntu0.2\tamd64",
             "ii \tx265\tx265\t3.5-2\tx265\t3.5-2\tamd64",
             "ii \tlibgcc-s1\tlibgcc-s1:amd64\t12.3.0-1ubuntu1~22.04\tgcc-12\t12.3.0-1ubuntu1~22.04\tamd64",
             "rc \tgone\tgone\t1.0\tgone\t1.0\tamd64", ""]
    found = {p["package"]: p for p in sources.ubuntu_packages(lines, tmp_path)}
    assert sorted(found) == ["ffmpeg", "libgcc-s1:amd64", "libsndfile1:amd64", "libssl3:amd64", "x265"]
    assert {name: p["gpl"] for name, p in found.items()} == {
        "ffmpeg": True, "libgcc-s1:amd64": True, "libsndfile1:amd64": True, "libssl3:amd64": False, "x265": True}
    assert found["libgcc-s1:amd64"]["why"] == "no copyright file"
    assert (found["libssl3:amd64"]["source"], found["libssl3:amd64"]["source_version"]) == ("openssl",
                                                                                            "3.0.2-0ubuntu1.20")


def test_a_python_package_is_marked_by_the_licence_it_declares_or_else_by_its_own_licence_files(tmp_path):
    sources = _sources_module()

    def dist(name, version, headers="", licence_file=None, record=()):
        info = tmp_path / f"{name}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n{headers}\n")
        files = [f"{info.name}/METADATA,,", *record]
        if licence_file:
            (info / licence_file[0]).write_text(licence_file[1])
            files.append(f"{info.name}/{licence_file[0]},,")
        (info / "RECORD").write_text("\n".join(files) + "\n")

    (tmp_path / "alpha.libs").mkdir()
    (tmp_path / "alpha.libs" / "libsndfile-1a2b.so.1.0.31").write_bytes(b"\x7fELF")
    dist("alpha", "1.0", "License-Expression: MIT", record=["alpha.libs/libsndfile-1a2b.so.1.0.31,,"])
    dist("beta", "2.0", "Classifier: License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)")
    dist("gamma", "3.0", licence_file=("COPYING", "GNU GENERAL PUBLIC LICENSE\nVersion 2, June 1991"))
    dist("delta", "4.0")
    dist("epsilon", "5.0", licence_file=("LICENSE", "BSD 3-Clause License"))
    # a declared licence is the package's own: the bundled code its licence files also name is not
    dist("zeta", "6.0", "License: BSD-3-Clause", licence_file=("LICENSE", "bundles GNU General Public License code"))
    found = {p["name"]: p for p in sources.python_packages(tmp_path, [])}
    assert {name: p["gpl"] for name, p in found.items()} == {
        "alpha": False, "beta": True, "gamma": True, "delta": True, "epsilon": False, "zeta": False}
    # what a wheel carries is never marked by its distribution's licence (tests/test_image_sources.py)
    assert found["alpha"]["licence"] == "MIT" and "bundled" not in found["alpha"]
    assert found["beta"]["licence"] == "GNU Lesser General Public License v3 (LGPLv3)"


def test_every_npm_package_is_listed_nested_ones_too(tmp_path):
    sources = _sources_module()

    def package(path, meta):
        (tmp_path / path).mkdir(parents=True)
        (tmp_path / path / "package.json").write_text(json.dumps(meta))

    package("node_modules/@openai/codex", {"name": "@openai/codex", "version": "0.166.0", "license": "Apache-2.0"})
    package("node_modules/a", {"name": "a", "version": "1.0.0", "license": "MIT"})
    package("node_modules/a/node_modules/b", {"name": "b", "version": "2.0.0", "license": {"type": "LGPL-2.1"}})
    package("node_modules/a/lib", {"name": "not-a-package-root", "version": "0"})
    found = sources.npm_packages([tmp_path / "node_modules"], [])
    assert [(p["name"], p["version"], p["gpl"]) for p in found] == [
        ("@openai/codex", "0.166.0", False), ("a", "1.0.0", False), ("b", "2.0.0", True)]


def test_what_the_images_stages_built_is_listed_as_each_stage_wrote_it(tmp_path):
    """ffmpeg's and fpcalc's stages write down what they built from source —
    each part with its licence and its source by the digest the stage
    checked — and the inventory lists every part of every stage's list; an
    image whose stages wrote none lists none."""
    sources = _sources_module()
    assert sources.built_parts(tmp_path / "none") == []
    (tmp_path / "fpcalc.json").write_text(json.dumps(_built()[2:]))
    (tmp_path / "ffmpeg.json").write_text(json.dumps(_built()[:2]))
    assert sources.built_parts(tmp_path) == _built()
    assert sources.BUILT == Path("/usr/local/share/doc/sautium/built")
    dockerfile = (SCRIPT.parent.parent / "backend" / "Dockerfile.mac").read_text(encoding="utf-8")
    assert dockerfile.count('built=/ffmpeg/usr/local/share/doc/sautium/built') == 1
    assert dockerfile.count('built=/fpcalc/usr/local/share/doc/sautium/built') == 1


def test_a_dsc_names_its_files_and_their_digests(tmp_path):
    sources = _sources_module()
    dsc = tmp_path / "sed_4.8-1ubuntu2.1.dsc"
    dsc.write_text("Format: 3.0 (quilt)\nSource: sed\nChecksums-Sha256:\n"
                   " " + "a" * 64 + " 1348048 sed_4.8.orig.tar.xz\n"
                   " " + "b" * 64 + " 61312 sed_4.8-1ubuntu2.1.debian.tar.xz\nFiles:\n x 1 y\n")
    assert sources._dsc_checksums(dsc) == {"sed_4.8.orig.tar.xz": "a" * 64,
                                           "sed_4.8-1ubuntu2.1.debian.tar.xz": "b" * 64}


# -- the files a tree pins on this repository's own releases (a Mac's tools) ----------------------

def test_a_release_is_signed_only_when_its_own_downloads_are_served_as_pinned(registry):
    """Every launcher refuses a file that is not the pinned one, and a Mac
    whose tools nothing serves runs without ffmpeg and git; upstream's pins
    are upstream's to serve, never fetched here."""
    release = _script()
    served_at = f"http://{registry.split('/')[0]}/the7oker/sautium/releases/download/"
    _Served.blobs["sautium-macos-tools-1-arm64.tar.xz"] = b"our tools"
    ours = (served_at + "macos-tools-1/sautium-macos-tools-1-arm64.tar.xz", hashlib.sha256(b"our tools").hexdigest())
    upstream = ("https://nodejs.org/dist/v0/node.tar.xz", "0" * 64)
    release.own_downloads_check({"macos-tools-arm64": ours, "node": upstream}, served_at)
    assert [path for path, _ in _Served.seen] == ["/the7oker/sautium/releases/download/macos-tools-1/"
                                                   "sautium-macos-tools-1-arm64.tar.xz"]
    with pytest.raises(release.Refused, match="not the file the tree pins"):
        release.own_downloads_check({"macos-tools-arm64": (ours[0], "0" * 64)}, served_at)
    with pytest.raises(release.Refused, match="publish it first"):
        release.own_downloads_check({"macos-tools-x86_64": (served_at + "macos-tools-1/gone.tar.xz", "0" * 64)},
                                    served_at)


def test_the_pins_are_read_from_the_commit_tagged(stand, monkeypatch):
    release = _script()
    monkeypatch.setattr(release, "REPO", stand.repo)
    assert release.pinned_at("HEAD") == {}                       # a tree without the file pins nothing
    shutil.copy2(SCRIPT.parent.parent / "desktop" / "downloads.py", stand.repo / "desktop" / "downloads.py")
    # What downloads.py reads beside itself is the commit's, never this tree's
    pg = json.loads((SCRIPT.parent.parent / "desktop" / "macos_pg.json").read_text(encoding="utf-8"))
    pg["assets"]["arm64"].update(url=release.OWN_DOWNLOADS + "macos-pg-9/pg-macos-arm64.tar.xz", sha256="9" * 64)
    (stand.repo / "desktop" / "macos_pg.json").write_text(json.dumps(pg), encoding="utf-8")
    tables = release.OWN_DOWNLOADS + "lb-tables-20261215-000003/tables.tar"
    (stand.repo / "desktop" / "lb_tables.json").write_text(json.dumps({"url": tables, "sha256": "8" * 64}))
    stand.commit("0.2.0")
    (stand.repo / "desktop" / "macos_pg.json").unlink()        # the working tree's is not read
    (stand.repo / "desktop" / "lb_tables.json").unlink()
    pinned = release.pinned_at("HEAD")
    assert pinned["macos-tools-arm64"][0].startswith(release.OWN_DOWNLOADS)
    assert not pinned["node"][0].startswith(release.OWN_DOWNLOADS)
    assert pinned["postgresql-macos-arm64"] == (release.OWN_DOWNLOADS + "macos-pg-9/pg-macos-arm64.tar.xz", "9" * 64)
    assert pinned["listenbrainz-tables"] == (tables, "8" * 64)
