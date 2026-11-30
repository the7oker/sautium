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
        (self.repo / "desktop" / "build_common.py").write_text(f'VERSION = "{version}"\n')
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
    for name in ("__init__.py", "updater.py", "release_verify.py", "release_images.py"):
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
import json  # noqa: E402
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


def _publish(runtime, variant="m0-a0-s0", platforms=("amd64", "arm64"), labels=None, said_arch=None) -> tuple:
    """An index of one image per platform in the served registry: (its
    digest, the sizes of each platform's layers)."""
    entries, sizes = [], {}
    for n, arch in enumerate(platforms, 1):
        config, raw = _blob({"architecture": said_arch or arch, "os": "linux", "config": {"Labels": labels or {
            release_images.LABEL_RUNTIME: runtime, release_images.LABEL_VARIANT: variant}}})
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


def _name_images(stand, registry, version, *, move=None, entries=None, publish=True, sizes_off=0):
    """A commit of the stand whose tree has the image's inputs and a list
    naming an image for each variant, published in the served registry."""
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
        index, sizes = _publish(key, variant) if publish else ("sha256:" + "9" * 64, {"amd64": 5, "arm64": 5})
        images[variant] = {"digest": index, "bytes": {arch: size + sizes_off for arch, size in sizes.items()}}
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
    (dict(move="node_user.py"), "built for other inputs"),
    (dict(move="agents/claude-code/package-lock.json"), "built for other inputs"),
    (dict(entries={}), "names no image for m0-a0-s0, m0-a1-s0, m1-a0-s1, m1-a1-s1"),
    (dict(publish=False), "does not serve"),
    (dict(sizes_off=1), "and the file says"),
], ids=["an input moved", "a file added under an input", "no image named", "a digest nobody serves",
        "other sizes than the file's"])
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
