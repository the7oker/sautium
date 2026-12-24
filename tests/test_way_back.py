"""A backup opens with the node's key alone, so on a node with no password it
is no way back by itself (OWNER-DATA-1, E1, E5): the key is random, and only
its exported identity file brings it back. `./sautium remove --data` told
every node that its backups and its password were the way back, just before
it deleted the one copy of the key. Every place that makes a backup and the
one that removes the node says it now, and no node with a password hears it.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from desktop import console_command as cc
from desktop import identity_file, node_identity
from tests.conftest import REPO_ROOT

BACKEND = REPO_ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

ALONE = "This node has no password, so its backups open only with its identity file."
OLDER = ("This node's identity was made by an older Sautium: its password no longer opens its backups, and it "
         "cannot be saved as an identity file.")
OLDER_RANDOM = ("This node's identity was made by an older Sautium: it has no password, and it cannot be saved as "
                "an identity file.")
UNREAD = "whether it has a password is not known"
BY_PASSWORD = "The identity comes back from its nickname and"


def _setup_script():
    spec = importlib.util.spec_from_file_location("sautium_setup_way_back", REPO_ROOT / "scripts" / "setup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup = _setup_script()


def _named(d: Path, *, anonymous: bool, signin=None) -> None:
    """An identity of a password's account, or of one with none."""
    node_identity.anonymous_account(d, "owner", source="form")
    account = node_identity.read_account(d)
    if not anonymous:
        info = json.loads((d / "node_info.json").read_text())
        (d / "node_info.json").write_text(json.dumps({**info, "anonymous": False}))
        node_identity.write_account(d, {**account, "anonymous": False, "signin": signin})


def _random(d):
    _named(d, anonymous=True)


def _password(d):
    _named(d, anonymous=False, signin="$argon2id$a-hash")


def _brought_without_its_passphrase(d):
    """An identity file with no passphrase carries no test of the password:
    the hash is missing, the password is not."""
    _named(d, anonymous=False)


def _older(d):
    """Of a Sautium before the account file: a key at the old cost."""
    _named(d, anonymous=False)
    (d / "account.json").unlink()


def _older_random(d):
    _named(d, anonymous=True)
    (d / "account.json").unlink()


def _older_random_before_the_flag(d):
    _older(d)
    info = {**json.loads((d / "node_info.json").read_text()), "username": "anonymous-12ab"}
    del info["anonymous"]
    (d / "node_info.json").write_text(json.dumps(info))


def _key_with_no_nickname(d):
    """The key a node was given at its first start, before any account."""
    _older(d)
    info = json.loads((d / "node_info.json").read_text())
    (d / "node_info.json").write_text(json.dumps({k: info[k] for k in ("node_id", "public_key_hex", "algorithm")}))


def _key_alone(d):
    _older(d)
    (d / "node_info.json").unlink()


def _info_damaged(d):
    _older(d)
    (d / "node_info.json").write_bytes(b"\0" * 64)


def _account_damaged(d):
    _named(d, anonymous=True)
    (d / "account.json").write_bytes(b"\0" * 64)


def _none(d):
    pass


KINDS = [(_random, cc.BY_FILE), (_password, cc.BY_PASSWORD), (_brought_without_its_passphrase, cc.BY_PASSWORD),
         (_older, cc.BY_FOLDER), (_older_random, cc.BY_FOLDER_ALONE),
         (_older_random_before_the_flag, cc.BY_FOLDER_ALONE), (_key_with_no_nickname, cc.BY_FILE),
         (_key_alone, cc.BY_FILE), (_account_damaged, cc.NOT_KNOWN), (_info_damaged, cc.NOT_KNOWN), (_none, None)]
SAID = {cc.BY_FILE: ALONE, cc.BY_FOLDER: OLDER, cc.BY_FOLDER_ALONE: OLDER_RANDOM, cc.NOT_KNOWN: UNREAD}


@pytest.fixture
def node(tmp_path, monkeypatch):
    """A checkout whose identity folder is also the backend's."""
    from config import settings
    monkeypatch.setattr(setup, "ROOT", tmp_path)
    monkeypatch.setattr(setup.agent, "ROOT", tmp_path)
    folder = tmp_path / "data" / "node_identity"
    folder.mkdir(parents=True)
    monkeypatch.setattr(settings, "p2p_identity_dir", str(folder))
    return folder


@pytest.mark.parametrize("make, way", KINDS)
def test_what_brings_the_key_back_is_read_off_the_folder(node, make, way):
    make(node)
    assert node_identity.way_back(node) == way


@pytest.mark.parametrize("make, way", [k for k in KINDS if k[1] in (cc.BY_FILE, cc.BY_FOLDER, cc.BY_FOLDER_ALONE)])
def test_only_a_node_that_can_save_an_identity_file_is_told_to(node, make, way):
    make(node)
    if way in (cc.BY_FOLDER, cc.BY_FOLDER_ALONE):
        with pytest.raises(identity_file.NothingToExport):
            identity_file.export(node, None)
    else:
        assert identity_file.export(node, None)


@pytest.mark.parametrize("make, way", KINDS)
def test_the_removal_says_what_this_node_comes_back_by(node, monkeypatch, capsys, make, way):
    """Before the nickname is typed: a node with a password hears what it
    heard, one without hears of its identity file, and nothing is claimed of
    one whose files do not read."""
    make(node)
    monkeypatch.setattr(setup, "refuse_root", lambda: None)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "something else")
    assert setup.main(["remove", "--data"]) == 1
    said = capsys.readouterr().out
    assert {w for w, words in {**SAID, cc.BY_PASSWORD: BY_PASSWORD}.items() if words in said} == {way} - {None}, said
    if way in (cc.BY_FOLDER, cc.BY_FOLDER_ALONE):
        assert f"Copy its identity folder first ({node}): without it nothing brings this node's backups back." in said
    if way == cc.BY_FILE:
        assert "Save that file first (./sautium identity export): without it nothing brings them back." in said
    assert asked == ["This node has no account. Type REMOVE to go on: " if way is None
                     else "Type REMOVE to go on: " if make in (_key_with_no_nickname, _key_alone, _info_damaged)
                     else "Type the node's nickname to go on: "]


def test_a_removal_whose_files_do_not_read_does_not_say_there_is_no_account(node, monkeypatch, capsys):
    (node / "account.json").write_bytes(b"\0" * 64)
    (node / "node_info.json").write_bytes(b"\0" * 64)
    monkeypatch.setattr(setup, "refuse_root", lambda: None)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "")
    assert setup.main(["remove", "--data"]) == 1
    assert UNREAD in capsys.readouterr().out and asked == ["Type REMOVE to go on: "]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads anything")
def test_a_folder_the_person_may_not_read_is_not_a_node_with_no_account(node):
    _random(node)
    node.chmod(0)
    try:
        assert setup.way_back() == (None, [cc.way_back_words(cc.NOT_KNOWN, "", "")])
    finally:
        node.chmod(0o700)


def test_every_kind_of_node_says_where_its_identity_file_is_saved():
    folder = cc.Place(cc.AGENT, "/home/u/sautium")
    assert {kind: cc.identity_export(cc.Place(kind)) for kind in cc.KINDS} == {
        cc.LAUNCHER: "Settings & Tools › Backup & Restore",
        cc.LAUNCHER_COPY: "Settings & Tools › Backup & Restore",
        cc.AGENT: f"./sautium identity export {cc.INSTALLED_FOLDER}",
        cc.LINUX: f"./sautium identity export {cc.INSTALLED_FOLDER}",
        cc.BY_HAND: 'see "Save the identity file" in docs/DOCKER.md'}
    assert "## Save the identity file\n" in (REPO_ROOT / "docs" / "DOCKER.md").read_text(encoding="utf-8")
    assert cc.identity_export(folder) == "cd /home/u/sautium && ./sautium identity export"
    # ... which is where the launcher's window has it
    window = (REPO_ROOT / "desktop" / "settings.py").read_text(encoding="utf-8")
    assert 'text="Export identity…"' in window
    from desktop import setup_words
    assert cc.IDENTITY_IN_WINDOW in setup_words.random_key(setup_words.WIZARD)[1]


@pytest.mark.parametrize("make, way", KINDS)
def test_the_page_and_the_command_line_say_it_beside_a_backup(node, monkeypatch, capsys, tmp_path, make, way):
    backup = pytest.importorskip("backup")
    import backup_job
    from config import settings
    from routers import host
    make(node)
    monkeypatch.setattr(host, "console_place", lambda: cc.Place(cc.BY_HAND))
    monkeypatch.setattr(settings, "backup_dir", str(tmp_path / "backup"))
    expected = cc.way_back_words(way, cc.IDENTITY_IN_CONTAINER, f"data/node_identity {cc.INSTALLED_FOLDER}")
    assert backup_job.state()["identity_words"] == expected
    assert (expected is None) == (way not in SAID) and SAID.get(way, "") in (expected or "")
    made = {"path": tmp_path / "a.sbk", "size": 10, "sha256": "ab", "dump_size": 9}
    monkeypatch.setattr(backup, "create", lambda **_k: made)
    assert backup._cmd_create(backup.parser().parse_args(["create"])) == 0
    said = capsys.readouterr().out
    assert str(made["path"]) in said and ((expected in said) if expected else ALONE not in said)
    # the launcher's window and the page say it themselves: their lines stay JSON
    assert backup._cmd_create(backup.parser().parse_args(["create", "--progress-json"])) == 0
    assert [json.loads(line)["phase"] for line in capsys.readouterr().out.splitlines()] == ["done"]


def test_a_launchers_page_names_the_folder_itself(node, monkeypatch):
    backup_job = pytest.importorskip("backup_job")
    from routers import host
    _older(node)
    monkeypatch.setattr(host, "console_place", lambda: cc.Place(cc.LAUNCHER))
    assert f"Keep a copy of its identity folder ({node}): " in backup_job.identity_words()


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_sheet_shows_the_sentence_only_when_the_node_says_one():
    shell = (BACKEND / "static" / "app-shell.js").read_text(encoding="utf-8")
    start = shell.index("    function paint(b) {", shell.index("  function openBackupSheet()"))
    paint = shell[start:shell.index("\n    }\n", start) + 6]
    driver = """
      const el = () => ({ textContent: '', hidden: null, disabled: null });
      const identity = el(), start = el(), stop = el(), keep = el(), msg = el(), stateEl = el();
      const out = [];
      %s
      for (const identity_words of ['Save that <file>', null]) {
        paint({ job: { running: false }, count: 0, keep_newest: 3, newest: null, identity_words });
        out.push([identity.hidden, identity.textContent]);
      }
      console.log(JSON.stringify(out));""" % paint
    result = subprocess.run([NODE, "-e", driver], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [[False, "Save that <file>"], [True, ""]]


def test_the_uninstaller_names_the_backups_among_what_it_deletes():
    """They are inside the data folder it removes, and a person makes them
    in order to reinstall."""
    from desktop import backup_task, config_manager
    assert backup_task.backup_dir().parent == config_manager.get_data_dir()
    script = (REPO_ROOT / "desktop" / "installer" / "sautium.iss").read_text(encoding="utf-8-sig")
    assert "'Also delete the database, settings, account key and the backups made on this computer?'" in script
