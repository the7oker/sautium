"""Media tools from upstream's archive (desktop/db_init._download_tool), a
Mac's own ffmpeg and git (desktop/macos_tools) and Node (install_node).

Every backend start installs a missing tool, and the next start only asks
whether the file and the stamp of its pin are there — so an installed binary
must be a whole one, and executable: zipfile drops the archive's mode bits. The archive is a local
file:// URL, pinned with its digest as desktop/downloads pins upstream's;
the download path is the same urlopen."""

import ast
import hashlib
import io
import os
import tarfile
import zipfile
from pathlib import Path

import pytest

from desktop import config_manager, db_init, downloads, macos_tools, utils
from tests.power_cut import Disk, PowerCut

REPO = Path(__file__).resolve().parent.parent


def _pin(monkeypatch, name, archive, digest=None):
    monkeypatch.setitem(downloads.ARTIFACTS, name, downloads.Artifact(
        archive.as_uri(), digest or hashlib.sha256(archive.read_bytes()).hexdigest()))


def test_a_downloaded_tool_lands_whole_and_executable(tmp_path, monkeypatch):
    archive = tmp_path / "deno-x86_64-apple-darwin.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("deno", "#!/bin/sh\necho deno\n")
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.setattr(utils, "get_project_root", lambda: root)
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)

    _pin(monkeypatch, "deno-test", archive)
    assert db_init._download_tool("deno", "deno-test")
    bin_dir = root / "deno" / "bin"
    assert os.access(bin_dir / "deno", os.X_OK)
    assert (bin_dir / "deno").read_text() == "#!/bin/sh\necho deno\n"
    assert not list(bin_dir.glob("*.part"))
    assert not (root / "_deno_download.zip").exists()
    monkeypatch.setattr(db_init, "IS_MACOS", True)
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: tmp_path / "data")
    assert str(bin_dir) in db_init.media_tool_dirs()


def test_a_moved_pin_brings_the_new_build_of_a_downloaded_tool(tmp_path, monkeypatch):
    """fpcalc is the content address: a release that moves its pin must
    reach every node, not only a fresh one."""
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.setattr(utils, "get_project_root", lambda: root)
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    for build in ("1", "2"):
        _pin(monkeypatch, "fpcalc-test", _tar(tmp_path / f"fp{build}.tar.gz",
                                              {"fpcalc": f"#!/bin/sh\necho {build}\n"}, mode="w:gz"))
        assert db_init._download_tool("fpcalc", "fpcalc-test")
        assert (root / "fpcalc" / "bin" / "fpcalc").read_text() == f"#!/bin/sh\necho {build}\n"
    (tmp_path / "fp2.tar.gz").unlink()        # at its pin: never fetched again
    assert db_init._download_tool("fpcalc", "fpcalc-test")


def test_an_archive_that_is_not_the_pinned_file_is_never_opened(tmp_path, monkeypatch):
    archive = tmp_path / "deno-x86_64-apple-darwin.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("deno", "#!/bin/sh\necho someone else\n")
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.setattr(utils, "get_project_root", lambda: root)
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    _pin(monkeypatch, "deno-test", archive, digest="0" * 64)

    assert not db_init._download_tool("deno", "deno-test")
    assert not (root / "deno" / "bin" / "deno").exists()
    assert sorted(p.name for p in root.rglob("*") if p.is_file()) == []


def _tar(path: Path, files: dict, links: dict = None, mode="w:xz") -> Path:
    """A tar archive of `files` {name: text} (executable) and `links`
    {name: target}."""
    with tarfile.open(path, mode) as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return path


TOOLS = {"bin/ffmpeg": "#!/bin/sh\necho ffmpeg 1\n", "bin/ffprobe": "#!/bin/sh\n",
         "git/bin/git": "#!/bin/sh\necho git\n", "README.txt": "ours\n"}


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """A Mac's data root and tree, the tools' pin for this interpreter's
    arch pointed at local archives."""
    data, tree = tmp_path / "data", tmp_path / "tree"
    data.mkdir()
    tree.mkdir()
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: data)
    monkeypatch.setattr(utils, "get_project_root", lambda: tree)
    monkeypatch.setattr(db_init, "IS_MACOS", True)
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    return type("Mac", (), {"data": data, "tree": tree, "tmp": tmp_path})


def test_a_macs_tools_are_put_in_place_whole_with_their_pin(mac, monkeypatch):
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t1.tar.xz", TOOLS,
                                                  {"git/libexec/git-core/git": "../../bin/git"}))
    assert not macos_tools.current(mac.data)
    assert macos_tools.ensure(mac.data)
    tools = mac.data / "tools"
    assert (tools / "bin" / "ffmpeg").read_text() == TOOLS["bin/ffmpeg"]
    assert os.access(tools / "git" / "bin" / "git", os.X_OK)
    assert (tools / "git" / "libexec" / "git-core" / "git").resolve() == (tools / "git" / "bin" / "git").resolve()
    assert macos_tools.current(mac.data)
    # Nothing beside the folder: the archive, the unpacked copy, the old one
    assert sorted(p.name for p in mac.data.iterdir()) == ["tools"]
    assert macos_tools.path_dirs(mac.data) == [str(tools / "bin"), str(tools / "git" / "bin")]


def test_a_moved_pin_replaces_the_folder_and_a_kept_one_downloads_nothing(mac, monkeypatch):
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t1.tar.xz", {**TOOLS, "bin/old": "x"}))
    assert macos_tools.ensure(mac.data)
    _pin(monkeypatch, macos_tools.artifact(),
         _tar(mac.tmp / "t2.tar.xz", {**TOOLS, "bin/ffmpeg": "#!/bin/sh\necho ffmpeg 2\n"}))
    assert not macos_tools.current(mac.data)
    assert macos_tools.ensure(mac.data)
    tools = mac.data / "tools"
    assert (tools / "bin" / "ffmpeg").read_text() == "#!/bin/sh\necho ffmpeg 2\n"
    assert not (tools / "bin" / "old").exists()
    assert sorted(p.name for p in mac.data.iterdir()) == ["tools"]
    (mac.tmp / "t2.tar.xz").unlink()       # current: never fetched again
    assert macos_tools.ensure(mac.data)


def test_an_archive_that_is_not_the_pinned_file_leaves_the_tools_there(mac, monkeypatch):
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t1.tar.xz", TOOLS))
    assert macos_tools.ensure(mac.data)
    said = []
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t2.tar.xz", {"bin/ffmpeg": "evil"}),
         digest="0" * 64)
    # The tools there stay and run: ffmpeg is there, at the earlier pin
    assert macos_tools.ensure(mac.data, said.append)
    assert not macos_tools.current(mac.data)
    assert (mac.data / "tools" / "bin" / "ffmpeg").read_text() == TOOLS["bin/ffmpeg"]
    assert said[-1].startswith("ffmpeg and git download failed")
    assert sorted(p.name for p in mac.data.iterdir()) == ["tools"]


def test_a_failed_swap_puts_the_old_folder_back_and_the_next_sweeps_what_a_kill_left(mac, monkeypatch):
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t1.tar.xz", TOOLS))
    assert macos_tools.ensure(mac.data)
    _pin(monkeypatch, macos_tools.artifact(),
         _tar(mac.tmp / "t2.tar.xz", {**TOOLS, "bin/ffmpeg": "#!/bin/sh\necho ffmpeg 2\n"}))
    replace = os.replace

    def refused_into_place(src, dst):
        if Path(dst) == mac.data / "tools" and ".tools-new-" in str(src):
            raise PermissionError("in use")
        replace(src, dst)
    monkeypatch.setattr(macos_tools.os, "replace", refused_into_place)
    with pytest.raises(PermissionError):
        macos_tools.install(mac.data)
    assert (mac.data / "tools" / "bin" / "ffmpeg").read_text() == TOOLS["bin/ffmpeg"]
    assert sorted(p.name for p in mac.data.iterdir()) == ["tools"]

    monkeypatch.setattr(macos_tools.os, "replace", replace)
    (mac.data / ".tools-new-killed" / "bin").mkdir(parents=True)
    (mac.data / ".tools-old-killed" / "tools").mkdir(parents=True)
    assert macos_tools.ensure(mac.data)
    assert (mac.data / "tools" / "bin" / "ffmpeg").read_text() == "#!/bin/sh\necho ffmpeg 2\n"
    assert sorted(p.name for p in mac.data.iterdir()) == ["tools"]


@pytest.mark.parametrize("links", [{"git/bin/x": "/etc/passwd"}, {"git/bin/x": "../../../../outside"}])
def test_a_link_out_of_the_folder_is_refused_and_leaves_nothing(mac, monkeypatch, links):
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t1.tar.xz", TOOLS, links))
    assert not macos_tools.ensure(mac.data)
    assert list(mac.data.iterdir()) == []


# -- a power cut (POWER-CUT-1): what a rename or a stamp vouches for is on the disk before it ------------

BIG = "#!/bin/sh\n" + "# a program's bytes\n" * 500


def test_a_power_cut_as_a_tool_gets_its_name_leaves_it_whole(tmp_path, monkeypatch):
    """deno's and Windows' ffmpeg's presence says they are installed
    (ensure_media_tools)."""
    monkeypatch.setattr(utils, "get_project_root", lambda: tmp_path / "app")
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    (tmp_path / "app").mkdir()
    _pin(monkeypatch, "deno-test", _tar(tmp_path / "deno.tar.gz", {"deno": BIG}, mode="w:gz"))
    disk = Disk(monkeypatch)
    disk.dies_at = "deno"
    with pytest.raises(PowerCut):
        db_init._download_tool("deno", "deno-test")
    disk.comes_back(tmp_path / "app")
    assert (tmp_path / "app" / "deno" / "bin" / "deno").read_text() == BIG


def test_a_power_cut_as_a_macs_tools_get_their_folder_leaves_them_whole(mac, monkeypatch):
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t.tar.xz", {**TOOLS, "bin/ffmpeg": BIG}))
    disk = Disk(monkeypatch)
    disk.dies_at = macos_tools.FOLDER
    with pytest.raises(PowerCut):
        macos_tools.ensure(mac.data)
    disk.comes_back(mac.data)
    assert macos_tools.ensure(mac.data) and (mac.data / "tools" / "bin" / "ffmpeg").read_text() == BIG


def test_a_power_cut_as_node_gets_its_folder_leaves_it_whole(mac, monkeypatch):
    monkeypatch.setattr(db_init.platform, "machine", lambda: "arm64")
    _pin(monkeypatch, "node-macos-arm64", _tar(mac.tmp / "node.tar.xz", {"node-v22.23.2-darwin-arm64/bin/node": BIG}))
    disk = Disk(monkeypatch)
    disk.dies_at = "node"
    with pytest.raises(PowerCut):
        db_init._download_node()
    disk.comes_back(mac.tree)
    assert (mac.tree / "node" / "bin" / "node").read_text() == BIG


def test_the_architecture_is_the_interpreters(monkeypatch):
    monkeypatch.setattr(macos_tools.platform, "machine", lambda: "arm64")
    assert macos_tools.artifact() == "macos-tools-arm64"
    monkeypatch.setattr(macos_tools.platform, "machine", lambda: "x86_64")     # under Rosetta too
    assert macos_tools.artifact() == "macos-tools-x86_64"
    assert {"macos-tools-arm64", "macos-tools-x86_64", "fpcalc-macos",
            "node-macos-arm64", "node-macos-x86_64"} <= set(downloads.ARTIFACTS)


def test_a_mac_fetches_its_fingerprinter_at_the_pin_whatever_path_holds(mac, monkeypatch):
    """The fingerprint is the content address: an fpcalc on PATH (Homebrew's
    1.6, which printed 49 of 78 16-bit FLACs otherwise) does not keep the
    pinned build from being fetched and put ahead of it."""
    elsewhere = mac.tmp / "homebrew" / "bin"
    elsewhere.mkdir(parents=True)
    for tool in ("fpcalc", "ffmpeg", "deno"):
        (elsewhere / tool).write_text("#!/bin/sh\n")
        (elsewhere / tool).chmod(0o755)
    monkeypatch.setenv("PATH", str(elsewhere))
    _pin(monkeypatch, macos_tools.artifact(), _tar(mac.tmp / "t.tar.xz", TOOLS))
    _pin(monkeypatch, "fpcalc-macos", _tar(
        mac.tmp / "fp.tar.gz", {"chromaprint-fpcalc-1.5.1-macos-universal/fpcalc": "#!/bin/sh\necho 1.5.1\n"},
        mode="w:gz"))

    assert db_init.ensure_media_tools() == {"ffmpeg": True, "fpcalc": True, "deno": True}
    fpcalc = mac.tree / "fpcalc" / "bin" / "fpcalc"
    assert fpcalc.read_text() == "#!/bin/sh\necho 1.5.1\n" and os.access(fpcalc, os.X_OK)
    assert (mac.data / "tools" / "bin" / "ffmpeg").exists()
    assert not (mac.tree / "deno").exists()          # deno from PATH is anyone's
    assert db_init.media_tool_dirs() == [
        str(mac.data / "tools" / "bin"), str(mac.data / "tools" / "git" / "bin"),
        str(mac.tree / "fpcalc" / "bin"), str(mac.tree / "deno" / "bin"), str(mac.tree / "node" / "bin")]


def test_windows_fetches_the_pinned_fingerprinter_whatever_path_holds_and_follows_its_pin(
        tmp_path, monkeypatch):
    """An fpcalc found on PATH no longer stands in for the pinned one, and a
    release that moves the pin reaches a node installed before it."""
    root, elsewhere = tmp_path / "app", tmp_path / "elsewhere"
    root.mkdir()
    elsewhere.mkdir()
    for tool in ("ffmpeg", "fpcalc", "deno"):      # a person's own, on PATH
        (elsewhere / tool).write_text("#!/bin/sh\n")
        (elsewhere / tool).chmod(0o755)
    monkeypatch.setenv("PATH", str(elsewhere))
    monkeypatch.setattr(utils, "get_project_root", lambda: root)
    monkeypatch.setattr(db_init, "IS_WINDOWS", True)
    monkeypatch.setattr(db_init, "IS_MACOS", False)
    for build in ("1", "2"):
        archive = tmp_path / f"fpcalc{build}.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("chromaprint-fpcalc-1.5.1-windows-x86_64/fpcalc.exe", f"build {build}")
        _pin(monkeypatch, "fpcalc", archive)
        assert db_init.ensure_media_tools() == {"ffmpeg": True, "fpcalc": True, "deno": True}
        assert db_init.pinned_fpcalc() == root / "fpcalc" / "bin" / "fpcalc.exe"
        assert db_init.pinned_fpcalc().read_text() == f"build {build}"
    assert not (root / "ffmpeg").exists() and not (root / "deno").exists()


def test_backend_env_names_the_pinned_fingerprinter(mac, monkeypatch):
    env = mac.tmp / "backend.env"
    config_manager.generate_env_file(config_manager.DEFAULT_CONFIG, env)
    assert config_manager.load_env_file(env)["FPCALC"] == str(mac.tree / "fpcalc" / "bin" / "fpcalc")
    monkeypatch.setattr(db_init, "IS_MACOS", False)          # no pinned build: the one on PATH
    config_manager.generate_env_file(config_manager.DEFAULT_CONFIG, env)
    assert config_manager.load_env_file(env)["FPCALC"] == ""


@pytest.mark.parametrize("platform,cores,threads", [
    ("win32", 32, "4"), ("win32", 2, "2"), ("darwin", 10, None)])
def test_the_backends_blas_commits_for_four_threads_at_most_on_windows(mac, monkeypatch, platform, cores, threads):
    """OpenBLAS commits a buffer per thread at its import, whatever it is
    asked to do: 1.3 GB more on 32 cores than for four (B-553). A
    value the person set stays."""
    from desktop import machine_tier, service_manager
    config_manager.get_data_dir().mkdir(parents=True, exist_ok=True)
    config_manager.generate_env_file(config_manager.DEFAULT_CONFIG, config_manager.get_data_dir() / "backend.env")
    monkeypatch.setattr(machine_tier, "usable_cores", lambda: cores)
    monkeypatch.setattr(service_manager.sys, "platform", platform)
    monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
    manager = service_manager.ServiceManager({"ports": {"web": 18999, "postgres": 15999}})
    assert manager.backend_env().get("OPENBLAS_NUM_THREADS") == threads
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "7")
    assert manager.backend_env()["OPENBLAS_NUM_THREADS"] == "7"


def test_a_gui_launch_puts_sautiums_tools_first_then_homebrews(mac, monkeypatch):
    monkeypatch.setattr(utils.sys, "platform", "darwin")
    monkeypatch.setattr(utils, "_MACOS_TOOL_DIRS", (str(mac.tmp),))
    ours = db_init.media_tool_dirs()
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", ours[0], "/bin"]))
    utils.repair_gui_path()
    assert os.environ["PATH"].split(os.pathsep) == ours + [str(mac.tmp), "/usr/bin", "/bin"]


def test_node_comes_from_nodejs_orgs_tarball_on_a_mac(mac, monkeypatch):
    monkeypatch.setattr(utils, "detect_node_version", lambda: None)
    monkeypatch.setattr(db_init.platform, "machine", lambda: "arm64")
    top = "node-v22.23.2-darwin-arm64/"
    _pin(monkeypatch, "node-macos-arm64", _tar(
        mac.tmp / "node.tar.xz",
        {top + "bin/node": "#!/bin/sh\necho v22\n", top + "lib/node_modules/npm/bin/npm-cli.js": "//\n"},
        {top + "bin/npm": "../lib/node_modules/npm/bin/npm-cli.js"}))
    said = []
    assert db_init.install_node(said.append)
    node = mac.tree / "node"
    assert os.access(node / "bin" / "node", os.X_OK)
    assert (node / "bin" / "npm").resolve() == (node / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js").resolve()
    assert said == ["Downloading Node.js (~27 MB)..."]
    assert sorted(p.name for p in mac.tree.iterdir()) == ["node"]
    monkeypatch.setattr(utils.sys, "platform", "darwin")
    assert utils.get_bundled_node_dir() == node
    assert utils.get_node_executable() == node / "bin" / "node"
    assert utils.get_npm_executable() == node / "bin" / "npm"


def test_node_is_unpacked_in_a_folder_whose_access_every_later_start_has(mac, monkeypatch):
    """tempfile's folder is its owner's alone, and on Windows a start as
    administrator makes the Administrators the owner: node/ moved out of it
    was closed to every ordinary start after. One a cut start left goes."""
    monkeypatch.setattr(utils, "detect_node_version", lambda: None)
    monkeypatch.setattr(db_init.platform, "machine", lambda: "arm64")
    _pin(monkeypatch, "node-macos-arm64", _tar(mac.tmp / "node.tar.xz", {"node-v22.23.2-darwin-arm64/bin/node": "#!/bin/sh\n"}))
    left = mac.tree / "_node_unpacked" / "node-v1-left"
    left.mkdir(parents=True)
    import tempfile
    monkeypatch.setattr(tempfile, "mkdtemp", lambda *a, **k: pytest.fail("a folder of tempfile's"))
    assert db_init.install_node(lambda said: None)
    assert sorted(p.name for p in mac.tree.iterdir()) == ["node"]


def test_the_backend_finds_the_node_the_launcher_unpacked_on_no_path_of_its_own(tmp_path, monkeypatch):
    """nodejs.org's Windows zip puts node.exe at <root>/node's top, on no PATH
    the backend has: its AI screens ask desktop/utils as the wizard does, so a
    launcher with that Node is never `node_missing`, and an install runs its
    npm.cmd. A Docker node, with no bundled Node, keeps its image's."""
    import sys
    import threading
    from desktop import agent_login
    monkeypatch.syspath_prepend(str(REPO / "backend"))
    import agent_install
    import claude_code
    import codex_cli
    settings_router = pytest.importorskip("routers.settings")
    root, node = tmp_path / "app", tmp_path / "app" / "node"
    node.mkdir(parents=True)
    for name, body in (("node.exe", "echo v22.23.2"), ("npm.cmd", "exit 0")):
        (node / name).write_text(f"#!/bin/sh\n{body}\n")
        (node / name).chmod(0o755)
    monkeypatch.setattr(utils, "get_project_root", lambda: root)
    # Windows' layout, the names in nodejs.org's zip, on the OS the test runs on
    monkeypatch.setitem(utils._BUNDLED_NODE, sys.platform, ("node.exe", "npm.cmd"))
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    monkeypatch.setattr(agent_install, "on_demand", lambda: False)
    for module in (claude_code, codex_cli):
        monkeypatch.setattr(module, "is_launcher_mode", lambda: True)
        monkeypatch.setattr(module.auth, "signed_in", lambda fresh=False: False)
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: None)
    monkeypatch.setattr(codex_cli, "get_codex_executable", lambda: None)
    assert (claude_code.get_state(), codex_cli.get_state()) == ("claude_missing", "codex_missing")

    handed = []
    monkeypatch.setattr(agent_login, "install_pinned",
                        lambda npm, prefix, cli: handed.append((npm, cli)) or (True, "installed"))
    monkeypatch.setattr(settings_router, "_claude_install_state", {})
    monkeypatch.setattr(settings_router, "_codex_install_state", {})
    for post, worker in ((settings_router.post_claude_install, "claude-install"),
                         (settings_router.post_codex_install, "codex-install")):
        post()                                  # a refusal is an HTTPException
        for thread in [t for t in threading.enumerate() if t.name == worker]:
            thread.join(10)
    assert handed == [(node / "npm.cmd", "claude-code"), (node / "npm.cmd", "codex")]
    assert settings_router._claude_install_state["error"] is None
    assert settings_router._codex_install_state["error"] is None

    monkeypatch.setitem(utils._BUNDLED_NODE, sys.platform, None)   # Linux: the Docker node's own, on PATH
    assert utils.get_node_executable() is None
    image = tmp_path / "image"
    image.mkdir()
    (image / "node").write_text("#!/bin/sh\necho v22.23.2\n")
    (image / "node").chmod(0o755)
    monkeypatch.setenv("PATH", str(image))
    assert utils.get_node_executable() == image / "node"
    assert codex_cli.get_state() == "codex_missing"


@pytest.fixture
def agents(mac, monkeypatch):
    """The AI screens on a launcher with no Node anywhere and neither CLI:
    the backend's modules, Node's pin for a Mac (arm64) at a local archive,
    `<tree>/node` laid out as nodejs.org's darwin tarball has it, and the
    CLI's install a stand-in that says which npm it was handed and whether
    a Node was there to run it."""
    import sys
    from desktop import agent_login
    monkeypatch.syspath_prepend(str(REPO / "backend"))
    import agent_install
    import claude_code
    import codex_cli
    settings_router = pytest.importorskip("routers.settings")
    monkeypatch.setitem(utils._BUNDLED_NODE, sys.platform, ("bin/node", "bin/npm"))
    monkeypatch.setenv("PATH", str(mac.tmp / "nothing"))
    monkeypatch.setattr(db_init.platform, "machine", lambda: "arm64")
    top = "node-v22.23.2-darwin-arm64/"
    _pin(monkeypatch, "node-macos-arm64", _tar(
        mac.tmp / "node.tar.xz", {top + "bin/node": "#!/bin/sh\necho v22.23.2\n", top + "bin/npm": "#!/bin/sh\n"}))
    fetched = []
    real_fetch = db_init.fetch
    monkeypatch.setattr(db_init, "fetch", lambda name, dest: fetched.append(name) or real_fetch(name, dest))
    monkeypatch.setattr(agent_install, "on_demand", lambda: False)
    for module in (claude_code, codex_cli):
        monkeypatch.setattr(module, "is_launcher_mode", lambda: True)
        monkeypatch.setattr(module.auth, "signed_in", lambda fresh=False: False)
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: None)
    monkeypatch.setattr(codex_cli, "get_codex_executable", lambda: None)
    handed = []
    monkeypatch.setattr(agent_login, "install_pinned", lambda npm, prefix, cli: handed.append(
        (npm, cli, utils.get_node_executable())) or (True, "installed"))
    told = []
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda word: told.append(
        (word, dict(getattr(settings_router, f"_{word}_install_state")))))
    for word in ("claude", "codex"):
        monkeypatch.setattr(settings_router, f"_{word}_install_state", {})

    def install(*words):
        import threading
        for word in words:                      # a refusal is an HTTPException
            getattr(settings_router, f"post_{word}_install")()
        for thread in [t for t in threading.enumerate() if t.name in {f"{w}-install" for w in words}]:
            thread.join(10)
        return [getattr(settings_router, f"_{w}_install_state") for w in words]

    return type("Agents", (), {
        "claude": claude_code, "codex": codex_cli, "router": settings_router, "install": staticmethod(install),
        "fetched": fetched, "handed": handed, "told": told, "node": mac.tree / "node"})


def test_an_agents_install_fetches_node_first_where_sautium_downloads_it(agents):
    """No Node anywhere on a Windows or Mac launcher: the AI screen offers the
    agent's install with the Node download it starts with, the install fetches
    nodejs.org's build into <tree>/node (db_init.install_node, the wizard's
    own) and then installs the CLI with that Node — found by its path, no
    restart, nothing on PATH — and the second agent's install finds it."""
    assert (agents.claude.get_state(), agents.codex.get_state()) == ("claude_missing", "codex_missing")
    assert agents.router._node_fetch_mb(utils.detect_node_version()) == 27

    [claude] = agents.install("claude")
    assert agents.fetched == ["node-macos-arm64"]
    node = agents.node / "bin" / "node"
    assert agents.handed == [(agents.node / "bin" / "npm", "claude-code", node)]
    assert claude == {"running": False, "fetching_node": False, "progress": "Claude Code installed", "error": None}
    assert [(s["fetching_node"], s["progress"]) for _, s in agents.told] == [
        (True, ""), (True, "Downloading Node.js (~27 MB)..."), (False, "Running npm install…"),
        (False, "Claude Code installed")]
    assert agents.router._node_fetch_mb(utils.detect_node_version()) is None

    [codex] = agents.install("codex")
    assert agents.fetched == ["node-macos-arm64"]
    assert agents.handed[1] == (agents.node / "bin" / "npm", "codex", node)
    assert codex["error"] is None


def test_two_installs_at_once_fetch_node_once(agents):
    claude, codex = agents.install("claude", "codex")
    assert agents.fetched == ["node-macos-arm64"]
    assert sorted(cli for _, cli, _ in agents.handed) == ["claude-code", "codex"]
    assert claude["error"] is None and codex["error"] is None


def test_a_failed_node_download_ends_the_install_with_its_reason_and_no_agent_install(
        agents, monkeypatch, caplog):
    gone = agents.node.parent.parent / "gone.tar.xz"
    monkeypatch.setitem(downloads.ARTIFACTS, "node-macos-arm64", downloads.Artifact(gone.as_uri(), "0" * 64))
    with caplog.at_level("ERROR", logger="desktop.db_init"):
        [claude] = agents.install("claude")
    assert claude["error"].startswith("Node.js download failed: ")
    assert "No such file" in claude["error"]
    assert (claude["running"], claude["fetching_node"]) == (False, False)
    assert agents.handed == []
    assert any("Failed to download Node.js" in r.getMessage() for r in caplog.records)
    assert sorted(p.name for p in agents.node.parent.iterdir()) == []
    # Offered again, the download with it
    assert agents.claude.get_state() == "claude_missing"
    assert agents.router._node_fetch_mb(utils.detect_node_version()) == 27


def test_a_launcher_that_fetches_no_node_says_node_missing_and_refuses_the_install(agents, monkeypatch):
    """Linux: Sautium downloads no Node there, so the screens say node_missing
    while the host has none of 18+, and an install is refused before
    anything is fetched or run."""
    from fastapi import HTTPException
    monkeypatch.setattr(db_init, "IS_MACOS", False)
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    assert (agents.claude.get_state(), agents.codex.get_state()) == ("node_missing", "node_missing")
    assert agents.router._node_fetch_mb(None) is None
    for word in ("claude", "codex"):
        with pytest.raises(HTTPException) as refused:
            agents.install(word)
        assert refused.value.status_code == 400
    assert db_init.install_node() is False
    assert (agents.fetched, agents.handed, agents.told) == ([], [], [])


def test_the_backend_has_no_node_lookup_of_its_own():
    """One lookup, desktop/utils', the bundled Node first: a second one in the
    backend found no Node on a Windows launcher whose owner had none on PATH."""
    for path in (REPO / "backend").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert not names & {"get_node_executable", "get_npm_executable", "detect_node_version"}, path
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.args):
            if getattr(call.func, "attr", getattr(call.func, "id", "")) == "which":
                assert not (isinstance(call.args[0], ast.Constant)
                            and call.args[0].value in ("node", "npm", "npm.cmd")), path


def _runs(node: ast.AST, program: str) -> bool:
    """A literal command line whose program is `program` — a list or tuple
    that starts with it and carries an option, as an argv does (a tuple of
    format names does not) — or a `which` of it."""
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        first, rest = node.elts[0], node.elts[1:]
        return (isinstance(first, ast.Constant) and first.value == program
                and any(isinstance(e, ast.Constant) and isinstance(e.value, str)
                        and e.value.startswith("-") for e in rest))
    if isinstance(node, ast.Call) and node.args:
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        arg = node.args[0]
        return name in ("which", "_which_tool", "_which") and isinstance(arg, ast.Constant) and arg.value == program
    return False


def test_nothing_runs_the_flac_command_line_tool():
    """FLAC is ffmpeg's own encoder and decoder everywhere: the flac and
    metaflac programs were installed and never run (B-514), so neither is
    downloaded any more."""
    found = []
    for folder in ("backend", "desktop", "mcp", "scripts"):
        for path in (REPO / folder).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found += [f"{path.relative_to(REPO)}:{n.lineno}" for n in ast.walk(tree)
                      if _runs(n, "flac") or _runs(n, "metaflac")]
    assert found == []
    assert "flac" not in downloads.ARTIFACTS
    assert "flac" not in db_init._MEDIA_TOOLS
