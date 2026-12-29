"""Microsoft's C++ runtime beside the Windows programs that import it
(desktop/vc_runtime.py, WIN-VCRT-1): read out of the pinned redistributable
by its Burn manifest, never run; kept unpacked beside the tree; placed into
a folder byte for byte, a folder that holds every DLL running on them while
the package cannot be had. The launcher's error mode makes a child that
cannot load a DLL end with its status (utils.fail_critical_errors).

The package is made in the test (tests/vc_redist_fakes.py) and served as a
file:// artifact."""

import ctypes
import hashlib
import os
import sys
import types
from pathlib import Path

import pytest

from desktop import downloads, utils, vc_runtime
from tests import vc_redist_fakes as fakes
from tests.power_cut import Disk


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(utils, "get_project_root", lambda: root)
    return root


@pytest.fixture
def fetched(monkeypatch):
    """The names of every package fetch."""
    seen = []
    fetch = vc_runtime.fetch
    monkeypatch.setattr(vc_runtime, "fetch", lambda name, *a, **k: (seen.append(name), fetch(name, *a, **k))[1])
    return seen


@pytest.mark.parametrize("source", ["a4", "a12"])
@pytest.mark.parametrize("signed", [True, False])
@pytest.mark.parametrize("attached_index", [1, 2])
def test_the_dlls_are_read_by_the_payload_the_manifest_names(source, signed, attached_index):
    """14.44 keeps the x64 runtime's cabinet as a12, 14.52 as a4: the id is
    the manifest's, never a constant; the attached containers follow the
    engine's original signature when there is one, in their order; a
    signed cabinet's reserve fields are stepped over."""
    package = fakes.redistributable(source=source, signed=signed, attached_index=attached_index)
    assert vc_runtime.unpack(package, vc_runtime.POSTGRESQL + vc_runtime.INTERPRETER) == fakes.dlls()


def test_a_package_of_another_shape_is_said_as_such():
    with pytest.raises(ValueError, match="not a Windows program"):
        vc_runtime.unpack(b"PK\3\4 a zip", vc_runtime.POSTGRESQL)
    package = bytearray(fakes.redistributable())
    at = package.index(b".wixburn")
    package[at:at + 8] = b".rsrc\0\0\0"
    with pytest.raises(ValueError, match="no .wixburn section"):
        vc_runtime.unpack(bytes(package), vc_runtime.POSTGRESQL)
    moved = fakes.redistributable(minimum="packages\\vcRuntimeMinimum_arm64\\cab1.cab")
    with pytest.raises(ValueError, match="names no packages"):
        vc_runtime.unpack(moved, vc_runtime.POSTGRESQL)
    fewer = {k: v for k, v in fakes.dlls().items() if k != "msvcp140.dll"}
    with pytest.raises(ValueError, match="msvcp140.dll is not in the package"):
        vc_runtime.unpack(fakes.redistributable(fewer), vc_runtime.POSTGRESQL)


def test_a_package_that_does_not_unpack_leaves_nothing_behind(root, tmp_path, monkeypatch):
    """Its digest is the pin's (a release that pinned the wrong file): the
    error is raised as it is, the download removed, nothing kept."""
    wrong = tmp_path / "VC_redist.x64.exe"
    wrong.write_bytes(b"MZ not a bundle" + b"\0" * 64)
    monkeypatch.setitem(downloads.ARTIFACTS, vc_runtime.ARTIFACT, downloads.Artifact(
        wrong.as_uri(), hashlib.sha256(wrong.read_bytes()).hexdigest()))
    (root / "bin").mkdir()
    with pytest.raises(ValueError):
        vc_runtime.place(root / "bin", vc_runtime.POSTGRESQL)
    assert sorted(p.name for p in root.iterdir()) == ["bin"]


def test_a_folder_gets_its_names_once_and_the_package_is_fetched_once(root, tmp_path, monkeypatch, fetched):
    artifact = fakes.pin(monkeypatch, tmp_path)
    said = []
    bin_dir = root / "pgsql" / "bin"
    bin_dir.mkdir(parents=True)
    vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL, said.append)
    assert said == [vc_runtime.DOWNLOADING] and fetched == [vc_runtime.ARTIFACT]
    assert sorted(p.name for p in bin_dir.iterdir()) == sorted(vc_runtime.POSTGRESQL)
    assert all((bin_dir / n).read_bytes() == fakes.dlls()[n] for n in vc_runtime.POSTGRESQL)
    # Kept unpacked beside the tree with the digest it came from; the package is gone
    assert (root / "vc-redist" / ".pinned").read_text() == artifact.sha256
    assert sorted(p.name for p in root.iterdir()) == ["pgsql", "vc-redist"]

    python = root / "python312"
    python.mkdir()
    (python / "vcruntime140.dll").write_bytes(b"MZ python.org's own")
    vc_runtime.place(python, vc_runtime.INTERPRETER, said.append)
    vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL, said.append)
    assert said == [vc_runtime.DOWNLOADING] and fetched == [vc_runtime.ARTIFACT]
    # python.org's own is older than the wheels' toolsets: the whole set is the package's
    assert {p.name: p.read_bytes() for p in python.iterdir()} == fakes.dlls()


def test_the_dlls_are_on_the_disk_before_they_have_their_names(root, tmp_path, monkeypatch, fetched):
    """The kept package's `.pinned` vouches for the copies beside it at every
    later start."""
    fakes.pin(monkeypatch, tmp_path)
    monkeypatch.setattr("tests.power_cut.IN_ITS_RECORD", 0)
    disk = Disk(monkeypatch)
    (root / "bin").mkdir()
    vc_runtime.place(root / "bin", vc_runtime.POSTGRESQL)
    assert [p.name for p in disk.unwritten(root)] == [".pinned"]        # small enough to go with the journal


def test_a_copy_of_another_pin_is_replaced_and_one_of_the_pin_is_left_as_it_is(root, tmp_path, monkeypatch,
                                                                               fetched):
    bin_dir = root / "bin"
    bin_dir.mkdir()
    fakes.pin(monkeypatch, tmp_path, fakes.dlls("14.44"))
    vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL)
    os.utime(bin_dir / "msvcp140.dll", ns=(2, 2))

    fakes.pin(monkeypatch, tmp_path, fakes.dlls("14.52"), source="a12")
    (bin_dir / "vcruntime140.dll").write_bytes(fakes.dlls("14.52")["vcruntime140.dll"])
    os.utime(bin_dir / "vcruntime140.dll", ns=(1, 1))
    vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL)
    assert fetched == [vc_runtime.ARTIFACT] * 2
    assert all((bin_dir / n).read_bytes() == fakes.dlls("14.52")[n] for n in vc_runtime.POSTGRESQL)
    assert (bin_dir / "msvcp140.dll").stat().st_mtime_ns != 2
    assert (bin_dir / "vcruntime140.dll").stat().st_mtime_ns == 1
    assert {p.suffix for p in bin_dir.iterdir()} == {".dll"}


def test_a_folder_that_holds_every_name_runs_on_them_while_the_package_cannot_be_had(root, tmp_path, monkeypatch,
                                                                                     caplog):
    bin_dir = root / "bin"
    bin_dir.mkdir()
    fakes.unreachable(monkeypatch, tmp_path)
    for name in vc_runtime.POSTGRESQL[:2]:
        (bin_dir / name).write_bytes(b"MZ the system's twin")
    with pytest.raises(vc_runtime.Unavailable, match="^Microsoft's C\\+\\+ runtime: "):
        vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL)

    (bin_dir / "msvcp140.dll").write_bytes(b"MZ an earlier pin's")
    vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL)
    assert "runs on the copies of Microsoft's C++ runtime it holds" in caplog.text
    assert (bin_dir / "msvcp140.dll").read_bytes() == b"MZ an earlier pin's"


def test_a_package_that_is_not_the_pins_is_refused_and_never_unpacked(root, tmp_path, monkeypatch):
    artifact = fakes.pin(monkeypatch, tmp_path)
    monkeypatch.setitem(downloads.ARTIFACTS, vc_runtime.ARTIFACT, downloads.Artifact(artifact.url, "3" * 64))
    monkeypatch.setattr(vc_runtime, "unpack", lambda *a: pytest.fail("unpacked"))
    with pytest.raises(vc_runtime.Unavailable, match="not the file this release pins"):
        vc_runtime.place(root, vc_runtime.POSTGRESQL)
    assert sorted(p.name for p in root.iterdir()) == []


def test_a_dll_a_running_program_holds_is_kept_until_a_later_start(root, tmp_path, monkeypatch, caplog):
    """Windows refuses to replace a DLL a process has loaded (an interpreter
    running from the folder): the copy there stays, said; a name the folder
    lacks that cannot be written is the disk's error."""
    bin_dir = root / "bin"
    bin_dir.mkdir()
    fakes.pin(monkeypatch, tmp_path)
    (bin_dir / "msvcp140.dll").write_bytes(b"MZ loaded")
    replace = os.replace

    def held(src, dst):
        if Path(dst).name == "msvcp140.dll" and Path(dst).parent == bin_dir:
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", held)
    vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL)
    assert (bin_dir / "msvcp140.dll").read_bytes() == b"MZ loaded"
    assert (bin_dir / "vcruntime140.dll").read_bytes() == fakes.dlls()["vcruntime140.dll"]
    assert "msvcp140.dll stays until a later start" in caplog.text
    assert {p.suffix for p in bin_dir.iterdir()} == {".dll"}

    (bin_dir / "msvcp140.dll").unlink()
    with pytest.raises(PermissionError):
        vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL)


@pytest.fixture
def backend_python(root, monkeypatch):
    """python312 as python.org's zip and pip leave it, on Windows, and the
    manager that starts the backend on it; a download of Python fails."""
    from desktop import python_env
    from desktop.service_manager import ServiceManager
    python = root / "python312"
    (python / "Lib" / "site-packages" / "pip").mkdir(parents=True)
    (python / "python.exe").write_bytes(b"MZ python")
    for name in ("vcruntime140.dll", "vcruntime140_1.dll"):
        (python / name).write_bytes(b"MZ python.org's own")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(python_env, "fetch", lambda *a, **k: pytest.fail("Python fetched again"))
    return types.SimpleNamespace(folder=python, manager=ServiceManager(
        {"ports": {"web": 18999, "postgres": 15999}}))


def _dlls_in(folder: Path) -> dict:
    return {p.name: p.read_bytes() for p in folder.glob("*.dll")}


def test_the_backends_python_gets_the_whole_runtime_and_starts_without_it(backend_python, tmp_path, monkeypatch,
                                                                          caplog):
    """python.org's zip carries the vcruntime140 pair alone, older than the
    wheels' toolsets; torch, mojimoji and the rest import msvcp140. Without
    the package the backend still starts on what is there, said in the log:
    what imports the rest fails on its own path, and the next start places
    it."""
    theirs = _dlls_in(backend_python.folder)
    fakes.unreachable(monkeypatch, tmp_path)
    assert backend_python.manager._ensure_backend_python() is True
    assert "The backend's C++ runtime is not in" in caplog.text
    assert _dlls_in(backend_python.folder) == theirs

    fakes.pin(monkeypatch, tmp_path)
    assert backend_python.manager._ensure_backend_python() is True
    assert _dlls_in(backend_python.folder) == fakes.dlls()


def test_an_installed_node_gets_the_pair_at_its_next_start_and_keeps_it(backend_python, root, tmp_path,
                                                                        monkeypatch, fetched):
    """A node of 0.3.16 or 0.3.17: the package unpacked beside the tree, the
    two msvcp DLLs in place, python.org's pair still there. The update's
    first start places the pair with no download, and nothing that asks
    whether the interpreter is whole puts the old one back."""
    fakes.pin(monkeypatch, tmp_path)
    vc_runtime.place(backend_python.folder, vc_runtime.LAUNCHER)        # what those releases placed
    assert (backend_python.folder / "vcruntime140.dll").read_bytes() == b"MZ python.org's own"
    assert fetched == [vc_runtime.ARTIFACT]
    for _ in range(2):
        assert backend_python.manager._ensure_backend_python() is True
        assert _dlls_in(backend_python.folder) == fakes.dlls()
    assert fetched == [vc_runtime.ARTIFACT]


def test_the_launchers_runtime_keeps_the_dlls_it_runs_on():
    """The launcher is the one that places them, on that very DLL: a rename
    aside leaves a moment with none, and nothing repairs a launcher that
    cannot start."""
    import ast
    assert not [name for name in vc_runtime.LAUNCHER if name.startswith("vcruntime")]
    source = (Path(__file__).parent.parent / "desktop" / "launcher.py").read_text(encoding="utf-8")
    placed = [ast.unparse(node.args[1]) for node in ast.walk(ast.parse(source))
              if isinstance(node, ast.Call) and ast.unparse(node.func) == "vc_runtime.place"]
    assert placed == ["vc_runtime.LAUNCHER"]


def test_the_launchers_runtime_is_its_own_interpreters_folder_only_where_the_installer_stamped_it(
        tmp_path, monkeypatch):
    from desktop.build_common import RUNTIME_STAMP
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(sys, "executable", str(runtime / "Sautium.exe"))
    monkeypatch.setattr(sys, "platform", "linux")
    (runtime / RUNTIME_STAMP).write_text("3.12.12+20251209")
    assert vc_runtime.launcher_runtime() is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert vc_runtime.launcher_runtime() == runtime
    (runtime / RUNTIME_STAMP).unlink()
    assert vc_runtime.launcher_runtime() is None                # a Python of a checkout is the person's


def test_the_launchers_children_end_on_a_missing_dll_rather_than_wait_behind_a_dialog(monkeypatch):
    """SEM_FAILCRITICALERRORS joins the mode the process has, before the
    first child; nothing off Windows."""
    calls = []
    kernel32 = types.SimpleNamespace(GetErrorMode=lambda: 0x8002, SetErrorMode=calls.append)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=kernel32), raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    utils.fail_critical_errors()
    assert calls == []
    monkeypatch.setattr(sys, "platform", "win32")
    utils.fail_critical_errors()
    assert calls == [0x8003]


def test_the_launcher_sets_the_error_mode_before_its_first_window():
    """In _run(), before the window whose steps start every program."""
    import ast
    source = (Path(__file__).parent.parent / "desktop" / "launcher.py").read_text(encoding="utf-8")
    run = next(node for node in ast.walk(ast.parse(source))
               if isinstance(node, ast.FunctionDef) and node.name == "_run")
    line = {node.func.id: node.lineno for node in ast.walk(run)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert line["fail_critical_errors"] < line["claim_windows_app_identity"] < line["LauncherApp"]


def test_the_launcher_places_its_runtimes_dlls_before_the_dhts_first_import():
    """libtorrent is imported once, by p2p_manager's import in _start_p2p:
    the DLLs must be beside the interpreter by then, or the DHT is off for
    the life of the process."""
    import ast
    source = (Path(__file__).parent.parent / "desktop" / "launcher.py").read_text(encoding="utf-8")
    start = next(node for node in ast.walk(ast.parse(source))
                 if isinstance(node, ast.FunctionDef) and node.name == "_start_p2p")
    placed = [node.lineno for node in ast.walk(start) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Attribute) and node.func.attr == "place"
              and isinstance(node.func.value, ast.Name) and node.func.value.id == "vc_runtime"]
    imported = [node.lineno for node in ast.walk(start)
                if isinstance(node, ast.ImportFrom) and node.module == "desktop.p2p.p2p_manager"]
    assert len(placed) == 1 and len(imported) == 1 and placed[0] < imported[0]


def test_the_pin_is_microsofts_own_file_by_the_digest_in_its_address():
    """Microsoft's download address carries the file's SHA-256: the pin is
    that file, a version (never aka.ms's moving name), on the host the
    notices list."""
    artifact = downloads.ARTIFACTS[vc_runtime.ARTIFACT]
    parts = artifact.url.split("/")
    assert artifact.url.startswith("https://download.visualstudio.microsoft.com/download/pr/")
    assert parts[-1] == "VC_redist.x64.exe"
    assert parts[-2] == artifact.sha256.upper()
    notices = (Path(__file__).parent.parent / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    row = next(line for line in notices.splitlines() if line.startswith("| Microsoft Visual C++"))
    assert "download.visualstudio.microsoft.com" in row and "no redistribution" in row
