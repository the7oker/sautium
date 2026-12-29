"""What a node runs is what its release names. A package comes from a
requirements file the release carries, at a version a floor admits — never
installed by name while the node runs — and a dependency that faces the
internet is held above its last published fix."""

import ast
import errno
import hashlib
import importlib.util
import json
import re
import subprocess
import types
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

REPO = Path(__file__).resolve().parent.parent

# Import name → distribution name, for the third-party modules the launcher's
# P2P layer imports. A module missing here fails the test below: name its
# distribution, and put that in desktop/requirements.txt.
_DISTRIBUTIONS = {
    "aiohttp": "aiohttp", "argon2": "argon2-cffi", "cryptography": "cryptography",
    "libtorrent": "libtorrent", "miniupnpc": "miniupnpc", "nacl": "PyNaCl",
    "psutil": "psutil", "psycopg2": "psycopg2-binary", "truststore": "truststore",
    "certifi": "certifi",
}


# The interpreters a node runs its packages on: the launcher's (Windows, both
# kinds of Mac) and the Docker image's (Linux, both architectures)
_RUNTIMES = {
    "windows": {"sys_platform": "win32", "platform_system": "Windows", "os_name": "nt",
                "platform_machine": "AMD64", "python_version": "3.12"},
    "mac": {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix",
            "platform_machine": "arm64", "python_version": "3.12"},
    "intel-mac": {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix",
                  "platform_machine": "x86_64", "python_version": "3.12"},
    "linux": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix",
              "platform_machine": "x86_64", "python_version": "3.11"},
    "linux-arm": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix",
                  "platform_machine": "aarch64", "python_version": "3.11"},
}


def _requirements(path: Path, runtime: str = "windows") -> dict:
    """The file's requirements that apply on `runtime`, by name; two lines of
    one name never both apply."""
    env = dict(_RUNTIMES[runtime], platform_python_implementation="CPython",
               implementation_name="cpython")
    found = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            req = Requirement(line)
            if req.marker is None or req.marker.evaluate(env):
                assert req.name.lower() not in found, f"two lines of {req.name} apply on {runtime}"
                found[req.name.lower()] = req
    return found


def _imports(paths) -> set:
    names = set()
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def _floor(req: Requirement) -> Version:
    floors = [Version(s.version) for s in req.specifier if s.operator in (">=", "==")]
    assert floors, f"{req.name} has no floor"
    return max(floors)


def test_the_launcher_requirements_carry_every_package_its_p2p_layer_imports():
    import sys
    sources = sorted((REPO / "desktop" / "p2p").rglob("*.py")) + [REPO / "desktop" / "portmap.py",
                                                                  REPO / "desktop" / "tls_trust.py"]
    third_party = _imports(sources) - set(sys.stdlib_module_names) - {"desktop"}
    unknown = third_party - set(_DISTRIBUTIONS)
    assert not unknown, f"name the distribution of {sorted(unknown)} in _DISTRIBUTIONS"
    required = _requirements(REPO / "desktop" / "requirements.txt")
    missing = sorted(_DISTRIBUTIONS[m] for m in third_party
                     if _DISTRIBUTIONS[m].lower() not in required)
    assert missing == []


def test_the_libtorrent_floor_is_a_windows_wheel_with_its_own_openssl():
    # 2.0.11's Windows wheel imported OpenSSL 1.1 DLLs from the system;
    # 2.0.13's and every later one link OpenSSL in. The floor is the 2.0
    # line's last release wherever a wheel of it exists (_WHEELS: not on an
    # Intel Mac before macOS 15).
    for runtime in _RUNTIMES:
        req = _requirements(REPO / "desktop" / "requirements.txt", runtime)["libtorrent"]
        assert _floor(req) >= Version("2.0.11" if runtime == "intel-mac" else "2.0.15"), runtime
    assert _floor(_requirements(REPO / "desktop" / "requirements.txt", "windows")["libtorrent"]) \
        >= Version("2.0.13")


# The last published fix of each package that faces the internet, as OSV
# listed it on 2026-11-02. A newer advisory raises the requirement and this
# line together.
_FIXED = {
    "backend": {"aiohttp": "3.14.4", "starlette": "1.3.1", "h11": "0.16.0", "anyio": "4.14.2",
                "cryptography": "50.0.0", "pynacl": "1.6.2", "certifi": "2026.10.18",
                "urllib3": "2.8.0", "requests": "2.33.0"},
    "desktop": {"aiohttp": "3.14.4", "cryptography": "50.0.0", "pynacl": "1.6.2"},
}
# Where a runtime has no wheel of the fix: cryptography publishes none for an
# Intel Mac past 48; 49 and 50 fixed its X.509 path validation and PKCS#7
# decryption, which no node may call while that holds.
_BELOW_THE_FIX = {"intel-mac": {"cryptography": "48.0.1"}}
_LEFT_UNFIXED = r"x509\.verification|x509 import verification|pkcs7"
# Wherever Brotli is installed the HTTP stack decodes br with it, a peer's
# request body to the launcher's sync server included: it is held above its
# decoder's fix (1.2.1) on the runtimes where an earlier release may have
# left a copy — the launcher's backend runtime, a Mac's shared one — and
# required on no other.
_BROTLI = {"backend": {"windows", "mac", "intel-mac"}, "desktop": {"mac", "intel-mac"}}
# What a runtime has a wheel of (PyPI, read 2026-11-02): its requirement must
# admit the first and none of the second, or that runtime builds from source.
_WHEELS = {"intel-mac": {"cryptography": "48.0.1", "libtorrent": "2.0.11"}}
_NO_WHEEL = {"intel-mac": {"cryptography": "49.0.0"}}


def test_what_faces_the_internet_is_held_above_its_last_published_fix():
    import re
    low = []
    for runtime in _RUNTIMES:
        for tree, fixed in _FIXED.items():
            required = _requirements(REPO / tree / "requirements.txt", runtime)
            for name, version in dict(fixed, **_BELOW_THE_FIX.get(runtime, {})).items():
                if name not in required or _floor(required[name]) < Version(version):
                    low.append(f"{tree} on {runtime}: {name} below {version}")
            if runtime in _BROTLI[tree]:
                if "brotli" not in required or _floor(required["brotli"]) < Version("1.2.1"):
                    low.append(f"{tree} on {runtime}: brotli below 1.2.1")
            elif "brotli" in required:
                low.append(f"{tree} on {runtime}: brotli installed where no copy was")
    assert low == []
    unfixed = re.compile(_LEFT_UNFIXED, re.IGNORECASE)
    assert [str(path.relative_to(REPO)) for tree in ("backend", "desktop", "mcp")
            for path in (REPO / tree).rglob("*.py")
            if unfixed.search(path.read_text(encoding="utf-8", errors="replace"))] == []


def test_each_runtime_admits_a_version_it_has_a_wheel_of_and_none_it_has_not():
    wrong = []
    for tree in ("backend", "desktop"):
        for runtime, versions in _WHEELS.items():
            required = _requirements(REPO / tree / "requirements.txt", runtime)
            wrong += [f"{tree} on {runtime}: {name} {version} not admitted"
                      for name, version in versions.items()
                      if name in required and not required[name].specifier.contains(version)]
        for runtime, versions in _NO_WHEEL.items():
            required = _requirements(REPO / tree / "requirements.txt", runtime)
            wrong += [f"{tree} on {runtime}: {name} {version} admitted"
                      for name, version in versions.items()
                      if name in required and required[name].specifier.contains(version)]
    assert wrong == []


def test_a_runtime_in_a_folder_of_any_script_is_found_whatever_the_locale(tmp_path):
    """The install record sits in the runtime's own site-packages, under a
    profile folder the user named; a launcher whose locale cannot spell that
    name still reads the path whole (Windows: a code page, not UTF-8)."""
    import subprocess
    import sys
    import venv
    runtime = tmp_path / "Користувач" / "runtime"
    venv.create(runtime, with_pip=False)
    bindir = "Scripts" if sys.platform == "win32" else "bin"
    python = runtime / bindir / ("python.exe" if sys.platform == "win32" else "python")
    probe = ("import sys; from desktop.service_manager import ServiceManager; "
             "sys.stdout.buffer.write(str(ServiceManager._deps_marker(sys.argv[1])).encode("
             "'utf-8', 'surrogateescape'))")
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C", "PYTHONCOERCECLOCALE": "0",
           "PYTHONUTF8": "0", "PYTHONPATH": str(REPO)}
    out = subprocess.run([sys.executable, "-X", "utf8=0", "-c", probe, str(python)],
                         capture_output=True, env=env, cwd=REPO)
    assert out.returncode == 0, out.stderr.decode(errors="replace")[-600:]
    marker = Path(out.stdout.decode("utf-8"))
    assert marker.name == ".sautium-backend-deps" and marker.parent.is_dir()
    assert "Користувач" in str(marker)


def _entry(name, version, data: bytes, url="https://files.example/x.whl"):
    import hashlib

    from desktop import locks
    filename = f"{name}-{version}-py3-none-any.whl"
    return locks.Entry(name, version, "core", filename, url.replace("x.whl", filename),
                       hashlib.sha256(data).hexdigest(), len(data), len(data), (name,), ())


class _Stage1:
    """A launcher's stage 1 against a runtime of its own: the lock, the fetch
    and pip stood in for, what pip was asked written down."""

    def __init__(self, tmp_path, monkeypatch, core):
        import subprocess
        import sys
        import venv

        from desktop import downloads, locks, python_env, service_manager
        from desktop.service_manager import ServiceManager
        self.tmp = tmp_path
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "data"))
        self.runtime = tmp_path / "runtime"
        bindir = "Scripts" if sys.platform == "win32" else "bin"
        self.python = str(self.runtime / bindir / ("python.exe" if sys.platform == "win32" else "python"))
        venv.create(self.runtime, with_pip=False)
        self.core = list(core)
        self.ml = [_entry("torch", "2.12.0", b"t")._replace(partition="ml")]
        self.site = Path(ServiceManager._deps_marker(self.python)).parent
        self.installed = {}                      # what the stand-in pip laid in: name -> version
        self.elsewhere = {}                      # name -> (version, folder): a copy outside site-packages
        self.uninstall_fails = None             # the package whose removal a held file stops
        self.lays = None                        # called with (a wheel, site-packages) for each the stand-in lays in
        self.pip = []
        self.real_pip = False                    # the runtime's own is run (_own_pip)
        monkeypatch.setattr(locks, "core_variant", lambda: "test-variant")
        monkeypatch.setattr(locks, "load", lambda variant: {"packages": [
            dict(e._asdict(), top_level=list(e.top_level), pth=list(e.pth)) for e in self.core + self.ml]})
        monkeypatch.setattr(python_env, "ml_dir", lambda: tmp_path / "ml")
        monkeypatch.setattr(python_env, "ensure_project_pth", lambda: None)

        def fetch_wheels(items, folder, progress=None, stop=None, workers=4):
            folder.mkdir(parents=True, exist_ok=True)
            out = []
            for e in sorted(items, key=lambda e: -e.size):
                (folder / e.filename).write_bytes(self.bytes_of[e.filename])
                out.append(folder / e.filename)
            return out

        self.bytes_of = {}
        monkeypatch.setattr(downloads, "fetch_wheels", fetch_wheels)
        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if self.real_pip:
                return real_run(cmd, *args, **kwargs)
            if "install" in cmd or "uninstall" in cmd:
                self.pip.append(cmd)
                if "install" in cmd:
                    for f in cmd[cmd.index("--quiet") + 1:]:
                        name, version = Path(f).name.split("-")[:2]
                        self.installed[name] = version
                        if self.lays is not None:
                            self.lays(Path(f), self.site)
                elif "uninstall" in cmd:
                    # pip removes package by package: the one a held file
                    # stops is put back, those before it are gone
                    for name in cmd[cmd.index("--quiet") + 1:]:
                        if name == self.uninstall_fails:
                            return subprocess.CompletedProcess(
                                cmd, 1, "", f"ERROR: [WinError 5] Access is denied: '{name}\\lib\\c10.dll'")
                        self.installed.pop(name, None)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "importlib.metadata as m" in " ".join(map(str, cmd)):
                site = Path(real_run([self.python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                     capture_output=True, text=True).stdout.strip())
                listed = [[n, v, str(site)] for n, v in self.installed.items()]
                listed += [[n, v, str(where)] for n, (v, where) in self.elsewhere.items()
                           if n not in self.installed]
                return subprocess.CompletedProcess(cmd, 0, json.dumps(listed), "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(service_manager.subprocess, "run", run)
        monkeypatch.setattr(ServiceManager, "_ensure_backend_python", lambda self, cb=None: True)
        monkeypatch.setattr(ServiceManager, "_get_backend_python", lambda _self: self.python)
        self.manager = ServiceManager({"ports": {"web": 18999, "postgres": 15999}})

    def serve(self, entry, data):
        self.bytes_of[entry.filename] = data

    def installs(self):
        return [c for c in self.pip if "install" in c]


def test_stage_one_lays_in_the_cores_missing_wheels_from_the_lock_and_no_more(tmp_path, monkeypatch):
    """No resolver on the machine: what the runtime lacks of the lock's core,
    or has at another version, is fetched, checked and laid in by pip with no
    index and no dependencies of its own; a start that finds it in place does
    nothing."""
    a, b = _entry("alpha", "1.0", b"a" * 10), _entry("beta", "2.0", b"b" * 20)
    stand = _Stage1(tmp_path, monkeypatch, [a, b])
    stand.serve(a, b"a" * 10)
    stand.serve(b, b"b" * 20)
    stand.installed["beta"] = "2.0"                     # in place at the lock's version
    assert stand.manager._ensure_backend_deps() is None
    [first] = stand.installs()
    assert first[first.index("install") + 1:first.index("--quiet")] == [
        "--isolated", "--no-index", "--no-deps", "--no-compile", "--no-warn-script-location"]
    assert [Path(f).name for f in first[first.index("--quiet") + 1:]] == [a.filename]
    assert not (tmp_path / "ml" / "core-wheels").exists()      # the wheels go once laid in
    assert stand.manager._ensure_backend_deps() is None
    assert len(stand.installs()) == 1                            # the record says nothing changed

    newer = _entry("beta", "2.1", b"B" * 30)
    stand.core = [a, newer]
    stand.serve(newer, b"B" * 30)
    assert stand.manager._ensure_backend_deps() is None          # a new release's lock
    assert [Path(f).name for f in stand.installs()[-1][stand.installs()[-1].index("--quiet") + 1:]] == [
        newer.filename]

    import shutil
    import venv
    shutil.rmtree(stand.runtime)
    venv.create(stand.runtime, with_pip=False)                   # the same path, a fresh runtime
    stand.installed.clear()
    assert stand.manager._ensure_backend_deps() is None
    assert len(stand.installs()) == 3


def test_a_wheel_changed_after_its_download_is_never_handed_to_pip(tmp_path, monkeypatch):
    a = _entry("alpha", "1.0", b"a" * 10)
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.serve(a, b"x" * 10)                                    # the fetch's file, then not the lock's
    failure = stand.manager._ensure_backend_deps()
    assert failure and "changed on the disk" in failure
    assert stand.installs() == [] and not (tmp_path / "ml" / "core-wheels" / a.filename).exists()


def test_once_the_stack_runs_from_its_folder_its_old_copy_in_site_packages_goes(tmp_path, monkeypatch):
    """A launcher from before the split had the model stack in the runtime's
    site-packages: where that copy is, whole, this release's stack, it runs
    until stage 2 made the folder, and the next start uninstalls it, once."""
    from desktop import locks, python_env
    a = _entry("alpha", "1.0", b"a")
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.serve(a, b"a")
    stand.installed.update(alpha="1.0", torch="2.12.0")
    assert stand.manager._ensure_backend_deps() is None
    assert not [c for c in stand.pip if "uninstall" in c]        # no folder yet: the old copy runs
    name = locks.stack_name(stand.ml)
    (tmp_path / "ml" / name).mkdir(parents=True)
    python_env.write_ml_state({"ready": name})
    assert stand.manager._ensure_backend_deps() is None
    [uninstall] = [c for c in stand.pip if "uninstall" in c]
    assert uninstall[-1] == "torch" and "alpha" not in uninstall
    site = Path(stand.manager._deps_marker(stand.python)).parent
    assert (site / python_env.ML_PTH).read_text(encoding="utf-8").strip() == str(tmp_path / "ml" / name)
    assert stand.manager._ensure_backend_deps() is None
    assert len([c for c in stand.pip if "uninstall" in c]) == 1


def test_a_release_that_moves_the_stack_alone_removes_the_old_copy_it_kept(tmp_path, monkeypatch):
    """An old copy kept whole as one of this release's stacks is foreign to
    the next release whose lock moved the stack and left the core as it was:
    the record names the stacks, so that start does its work, and removes it."""
    a = _entry("alpha", "1.0", b"a")
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.serve(a, b"a")
    stand.installed.update(alpha="1.0", torch="2.12.0")
    assert stand.manager._ensure_backend_deps() is None
    assert not [c for c in stand.pip if "uninstall" in c]        # this release's, whole: it runs
    stand.ml[:] = [_entry("torch", "2.13.0", b"t2")._replace(partition="ml")]
    assert stand.manager._ensure_backend_deps() is None
    [uninstall] = [c for c in stand.pip if "uninstall" in c]
    assert uninstall[-1] == "torch" and stand.installed == {"alpha": "1.0"}


def test_an_old_copy_resolved_for_another_core_is_removed_and_the_node_starts_without_it(
        tmp_path, monkeypatch):
    """A stack runs only on the core it was resolved with (FIRST-RUN-1 P5):
    an old copy at a version this release's lock does not name, or short of
    a package it does, is uninstalled at once — the node starts Nano, and
    stage 2 lays in this release's stack and attaches it live."""
    a = _entry("alpha", "1.0", b"a")
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.ml.append(_entry("numba", "0.68.1", b"n")._replace(partition="ml"))
    stand.serve(a, b"a")
    stand.installed.update(alpha="1.0", torch="2.11.0", numba="0.68.1")
    assert stand.manager._ensure_backend_deps() is None
    [uninstall] = [c for c in stand.pip if "uninstall" in c]
    assert uninstall[-2:] == ["numba", "torch"]
    assert set(stand.installed) == {"alpha"}
    assert stand.manager._ensure_backend_deps() is None          # recorded: nothing to do again
    assert len(stand.pip) == 1

    stand.installed.update(torch="2.12.0")                       # this release's versions, numba missing
    stand.manager._deps_marker(stand.python).unlink()
    assert stand.manager._ensure_backend_deps() is None
    assert "torch" not in stand.installed


def test_a_stacks_folder_resolved_for_another_core_loses_its_pointer(tmp_path, monkeypatch):
    """An update whose lock moved the model stack: the folder the last
    release laid in is not run on this core — the pointer goes, the node
    starts Nano, and stage 2 builds this release's folder beside it."""
    from desktop import locks, python_env
    a = _entry("alpha", "1.0", b"a")
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.serve(a, b"a")
    site = Path(stand.manager._deps_marker(stand.python)).parent
    (tmp_path / "ml" / "0ld5tack0000").mkdir(parents=True)
    python_env.write_ml_state({"ready": "0ld5tack0000"})
    python_env.write_ml_pointer(site, tmp_path / "ml" / "0ld5tack0000")
    assert stand.manager._ensure_backend_deps() is None
    assert not (site / python_env.ML_PTH).exists()
    assert (tmp_path / "ml" / "0ld5tack0000").is_dir()          # stage 2's clean-up, once it is replaced

    name = locks.stack_name(stand.ml)
    (tmp_path / "ml" / name).mkdir()
    python_env.write_ml_state({"ready": name})
    assert stand.manager._ensure_backend_deps() is None
    assert (site / python_env.ML_PTH).read_text(encoding="utf-8").strip() == str(tmp_path / "ml" / name)


def test_a_core_package_only_the_stacks_folder_carries_is_laid_into_site_packages(tmp_path, monkeypatch):
    """A release that moves a package from the stack to the core finds it,
    once, in the stack's folder: that copy goes with the folder, so the core
    lays in its own — never a record that vouches for a package a clean-up
    then removes."""
    a = _entry("filelock", "4.7.0", b"f" * 5)
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.serve(a, b"f" * 5)
    stand.elsewhere["filelock"] = ("4.7.0", tmp_path / "ml" / "old")
    assert stand.manager._ensure_backend_deps() is None
    [install] = stand.installs()
    assert [Path(f).name for f in install[install.index("--quiet") + 1:]] == [a.filename]


def test_an_old_copy_at_this_releases_versions_that_does_not_uninstall_is_tried_at_the_next_start(
        tmp_path, monkeypatch):
    """A file held (a scanner) stops pip at one package of an old copy whose
    versions are this release's: the folder lays in the rest at the same
    versions, the node starts, and the next start removes what is left."""
    from desktop import locks, python_env
    a = _entry("alpha", "1.0", b"a")
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.ml.append(_entry("numba", "0.68.1", b"n")._replace(partition="ml"))
    stand.serve(a, b"a")
    stand.installed.update(alpha="1.0", torch="2.12.0", numba="0.68.1")
    name = locks.stack_name(stand.ml)
    (tmp_path / "ml" / name).mkdir(parents=True)
    python_env.write_ml_state({"ready": name})
    stand.uninstall_fails = "torch"
    assert stand.manager._ensure_backend_deps() is None
    assert stand.installed == {"alpha": "1.0", "torch": "2.12.0"}
    stand.uninstall_fails = None
    assert stand.manager._ensure_backend_deps() is None
    assert len([c for c in stand.pip if "uninstall" in c]) == 2 and "torch" not in stand.installed
    assert stand.manager._ensure_backend_deps() is None
    assert len([c for c in stand.pip if "uninstall" in c]) == 2


def test_an_old_copy_for_another_core_that_does_not_uninstall_leaves_the_start_to_the_backend(
        tmp_path, monkeypatch):
    """A file another program holds stops pip at one package of an old copy
    resolved for another core: the node starts all the same — the backend
    runs no stack the rest would shadow (ml_stack.foreign) — and the next
    start removes the rest, no record written meanwhile."""
    a = _entry("alpha", "1.0", b"a")
    stand = _Stage1(tmp_path, monkeypatch, [a])
    stand.ml.append(_entry("numba", "0.68.1", b"n")._replace(partition="ml"))
    stand.serve(a, b"a")
    stand.installed.update(alpha="1.0", torch="2.11.0", numba="0.67.0")
    stand.uninstall_fails = "torch"
    assert stand.manager._ensure_backend_deps() is None
    assert stand.installed == {"alpha": "1.0", "torch": "2.11.0"}
    assert not stand.manager._deps_marker(stand.python).exists()
    stand.uninstall_fails = None
    assert stand.manager._ensure_backend_deps() is None
    assert stand.installed == {"alpha": "1.0"}
    assert stand.manager._deps_marker(stand.python).exists()


def test_a_pointer_whose_folder_is_gone_is_removed(tmp_path, monkeypatch):
    from desktop import python_env
    monkeypatch.setattr(python_env, "ml_dir", lambda: tmp_path / "ml")
    site = tmp_path / "site"
    site.mkdir()
    (tmp_path / "ml" / "abc").mkdir(parents=True)
    python_env.write_ml_state({"ready": "abc"})
    assert python_env.ensure_ml_pth(site, {"abc": {}}) == tmp_path / "ml" / "abc"
    assert (site / python_env.ML_PTH).exists()
    (tmp_path / "ml" / "abc").rmdir()
    assert python_env.ensure_ml_pth(site, {"abc": {}}) is None and not (site / python_env.ML_PTH).exists()


# -- the wheel fetcher -----------------------------------------------------------------------

class _Wheels:
    """A local server of wheels that honours Range, and cuts a body short
    when told to (a line that broke)."""

    def __init__(self, files: dict, ranges: bool = True):
        import http.server
        import threading
        self.files, self.cut, self.asked = files, {}, []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                data = outer.files[self.path.lstrip("/")]
                rng = self.headers.get("Range")
                outer.asked.append((self.path, rng))
                start = int(rng.split("=")[1].rstrip("-")) if rng and ranges else 0
                if start >= len(data) and rng and ranges:
                    self.send_response(416)
                    self.end_headers()
                    return
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(data) - start))
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.end_headers()
                cut = outer.cut.pop(self.path.lstrip("/"), None)
                self.wfile.write(data[start:cut] if cut else data[start:])
                if cut:
                    self.wfile.flush()
                    self.connection.shutdown(2)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/"

    def entry(self, name, data):
        self.files[f"{name}-1.0-py3-none-any.whl"] = data
        return _entry(name, "1.0", data, url=self.base + "x.whl")

    def close(self):
        self.server.shutdown()


def test_a_wheel_broken_off_goes_on_from_its_part_and_is_checked_whole(tmp_path):
    from desktop import downloads
    server = _Wheels({})
    try:
        big, small = server.entry("big", bytes(range(256)) * 4000), server.entry("small", b"s" * 100)
        server.cut[big.filename] = 300_000
        with pytest.raises(OSError):
            downloads.fetch_wheels([big, small], tmp_path)
        part = tmp_path / (big.filename + ".part")
        assert part.exists() and 0 < part.stat().st_size < big.size
        assert not (tmp_path / big.filename).exists()
        seen = []
        files = downloads.fetch_wheels([big, small], tmp_path, lambda d, t: seen.append((d, t)))
        assert [f.name for f in files] == [big.filename, small.filename]
        assert (tmp_path / big.filename).read_bytes() == bytes(range(256)) * 4000
        assert (f"/{big.filename}", "bytes=300000-") in server.asked
        assert seen[-1] == (big.size + small.size, big.size + small.size)
    finally:
        server.close()


def test_a_server_that_answers_a_range_with_the_whole_file_starts_it_again(tmp_path):
    from desktop import downloads
    server = _Wheels({}, ranges=False)
    try:
        big = server.entry("big", b"q" * 50_000)
        (tmp_path / (big.filename + ".part")).write_bytes(b"q" * 1000)
        [got] = downloads.fetch_wheels([big], tmp_path)
        assert got.read_bytes() == b"q" * 50_000
    finally:
        server.close()


def test_a_wheel_that_is_not_the_locks_file_is_refused_and_leaves_nothing(tmp_path):
    from desktop import downloads
    server = _Wheels({})
    try:
        good = server.entry("good", b"g" * 10)
        bad = good._replace(sha256="0" * 64)
        with pytest.raises(downloads.Refused, match="not the file this release's lock names"):
            downloads.fetch_wheels([bad], tmp_path)
        assert list(tmp_path.iterdir()) == []
        (tmp_path / (good.filename + ".part")).write_bytes(b"X" * 5)     # a part that is not a prefix
        with pytest.raises(downloads.Refused):
            downloads.fetch_wheels([good], tmp_path)
        assert list(tmp_path.iterdir()) == []
    finally:
        server.close()


def test_a_server_whose_file_is_not_the_locks_size_is_refused_before_its_bytes(tmp_path):
    from desktop import downloads
    server = _Wheels({})
    try:
        e = server.entry("short", b"s" * 100)
        long = e._replace(size=200)
        with pytest.raises(downloads.Refused, match="the server's file is 100 bytes"):
            downloads.fetch_wheels([long], tmp_path)
        (tmp_path / (e.filename + ".part")).write_bytes(b"s" * 150)        # beyond its end
        with pytest.raises(downloads.Refused, match="ends before 150 bytes"):
            downloads.fetch_wheels([long], tmp_path)
        assert list(tmp_path.iterdir()) == []
    finally:
        server.close()


def test_a_stop_keeps_what_was_fetched_and_the_part(tmp_path):
    import threading

    from desktop import downloads
    server = _Wheels({})
    try:
        big = server.entry("big", b"z" * 5_000_000)
        stop = threading.Event()

        def progress(done, total):
            if done > 1_000_000:
                stop.set()

        with pytest.raises(downloads.Stopped):
            downloads.fetch_wheels([big], tmp_path, progress, stop=stop)
        assert (tmp_path / (big.filename + ".part")).exists()
    finally:
        server.close()


def test_the_launcher_installs_no_package_while_it_runs():
    """The bootstraps install desktop/requirements.txt before the launcher
    starts; the launcher and its setup window install nothing by name."""
    offenders = []
    for name in ("launcher.py", "wizard.py"):
        tree = ast.parse((REPO / "desktop" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.List):
                words = {e.value for e in node.elts if isinstance(e, ast.Constant)}
                if {"pip", "install"} <= words:
                    offenders.append(f"{name}:{node.lineno}")
    assert offenders == []


def test_no_pip_of_the_nodes_hears_what_the_person_set_for_their_own():
    """PIP_REQUIRE_VIRTUALENV, PIP_USER, PIP_TARGET, PIP_NO_DEPS: a node's
    child has its person's environment, and each of these stops or misplaces
    an install."""
    runs, deaf = [], []
    for path in [*(REPO / "backend").rglob("*.py"), *(REPO / "desktop").rglob("*.py")]:
        if path == REPO / "desktop" / "lock_split.py":       # the maintainer's own, at a release
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            words = ([e.value for e in node.elts if isinstance(e, ast.Constant)] if isinstance(node, ast.List)
                     else node.value.split("'") if isinstance(node, ast.Constant) and isinstance(node.value, str)
                     and "pip._internal" in node.value else [])
            pip = "pip" in words or isinstance(node, ast.List) and any(
                isinstance(e, ast.Name) and e.id == "PIP_ALONE" for e in node.elts)
            if (pip and {"install", "uninstall"} & set(words)) or "install" in words:
                runs.append(f"{path.relative_to(REPO)}:{node.lineno}")
                deaf += [runs[-1]] if "--isolated" in words else []
    assert len(runs) == 6 and deaf == runs


# -- first-run downloads -----------------------------------------------------------------

def test_every_first_run_download_is_a_version_with_its_digest():
    import re
    from desktop.downloads import ARTIFACTS
    for name, artifact in ARTIFACTS.items():
        assert artifact.url.startswith("https://"), name
        assert not re.search(r"latest|release-essentials", artifact.url), name
        assert re.fullmatch(r"[0-9a-f]{64}", artifact.sha256), name


def test_the_readme_names_every_place_a_release_downloads_from():
    """"What leaves your machine" is a whole list: the hosts the pinned
    downloads, the locks' wheels and the agents' packages come from, each by
    the name the README gives it."""
    from desktop.downloads import ARTIFACTS
    urls = [a.url for a in ARTIFACTS.values()]
    for lock in (REPO / "backend/locks").glob("*.json"):
        urls += [e["url"] for e in json.loads(lock.read_text(encoding="utf-8"))["packages"]]
    for lock in REPO.glob("backend/agents/*/package-lock.json"):
        urls += [e["resolved"] for e in json.loads(lock.read_text(encoding="utf-8"))["packages"].values()
                 if "resolved" in e]
    called = {"github.com": "GitHub", "pythonhosted.org": "PyPI", "npmjs.org": "npm"}
    domains = {re.search(r"([^.]+\.[^.]+)$", urlsplit(url).hostname)[1] for url in urls}
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    section = readme.partition("## What leaves your machine")[2].partition("\n## ")[0]
    assert {d for d in domains if called.get(d, d) not in section} == set()


def test_a_download_that_matches_lands_whole(tmp_path, monkeypatch):
    import hashlib
    from desktop import downloads
    source = tmp_path / "upstream.zip"
    source.write_bytes(b"the pinned bytes" * 1000)
    monkeypatch.setitem(downloads.ARTIFACTS, "thing", downloads.Artifact(
        source.as_uri(), hashlib.sha256(source.read_bytes()).hexdigest()))
    seen = []
    dest = downloads.fetch("thing", tmp_path / "got" / "thing.zip", lambda d, t: seen.append(d))
    assert dest.read_bytes() == source.read_bytes()
    assert seen[-1] == len(source.read_bytes())
    assert sorted(p.name for p in dest.parent.iterdir()) == ["thing.zip"]


def test_a_download_that_does_not_match_is_refused_and_leaves_nothing(tmp_path, monkeypatch):
    import pytest
    from desktop import downloads
    source = tmp_path / "upstream.zip"
    source.write_bytes(b"something else")
    monkeypatch.setitem(downloads.ARTIFACTS, "thing", downloads.Artifact(source.as_uri(), "0" * 64))
    with pytest.raises(downloads.Refused, match="not the file this release pins"):
        downloads.fetch("thing", tmp_path / "got" / "thing.zip")
    assert list((tmp_path / "got").iterdir()) == []


def test_a_download_that_broke_off_is_the_lines_trouble_not_a_wrong_file(tmp_path, monkeypatch):
    """It read "is not the file this release pins" (until 2026-12-23), which
    sounds like tampering."""
    from desktop import downloads
    body = b"z" * 5_000_000
    server = _Wheels({"thing.zip": body})
    monkeypatch.setitem(downloads.ARTIFACTS, "thing", downloads.Artifact(
        server.base + "thing.zip", hashlib.sha256(body).hexdigest()))
    try:
        server.cut["thing.zip"] = 3_000_000
        with pytest.raises(OSError) as broke:
            downloads.fetch("thing", tmp_path / "got" / "thing.zip")
        assert downloads.advice(broke.value) == "check the internet connection, then press Try Again."
        assert list((tmp_path / "got").iterdir()) == []
        assert downloads.fetch("thing", tmp_path / "got" / "thing.zip").read_bytes() == body
    finally:
        server.close()


def test_what_to_do_about_a_failed_download_is_said_by_its_cause():
    from desktop import downloads
    from desktop.vc_runtime import Unavailable
    full = OSError(errno.ENOSPC, "No space left on device")
    assert downloads.advice(full).startswith("the disk is full. ")
    assert "not the file this release names" in downloads.advice(downloads.Refused("x"))
    assert downloads.advice(TimeoutError("timed out")).startswith("check the internet connection")
    try:
        try:
            raise full
        except OSError as e:
            raise Unavailable("Microsoft's C++ runtime: no space") from e
    except Unavailable as wrapped:
        assert downloads.advice(wrapped).startswith("the disk is full. ")


@pytest.fixture
def python312(tmp_path, monkeypatch):
    """The embedded Python's install with small archives: `python.exe` runs
    only beside its library, as the real one does."""
    import zipfile
    from desktop import python_env
    monkeypatch.setattr(python_env, "get_python_dir", lambda: tmp_path / "python312")
    fetched = []

    def fetch(name, dest, progress=None):
        fetched.append(name)
        if name == "python":
            with zipfile.ZipFile(dest, "w") as z:
                z.writestr("python.exe", "MZ")
                z.writestr("python312.dll", "MZ")
                z.writestr("python312._pth", "python312.zip\n#import site\n")
    monkeypatch.setattr(python_env, "fetch", fetch)

    def pip(folder, progress_cb=None):
        fetched.append("pip")
        assert (folder / "python312.dll").exists()
        (folder / "Lib" / "site-packages" / "pip").mkdir(parents=True)
        return True
    monkeypatch.setattr(python_env, "_install_pip", pip)
    return types.SimpleNamespace(env=python_env, dir=tmp_path / "python312", fetched=fetched, pip=pip)


def test_a_disk_that_fills_leaves_no_half_python_behind(python312, monkeypatch):
    """The archive was unpacked in place: a python.exe without its library
    stood for the runtime at every later start (until 2026-12-23)."""
    import zipfile
    whole = zipfile.ZipFile.extractall

    def cut(self, path=None, *a, **k):
        self.extract("python.exe", path)
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(zipfile.ZipFile, "extractall", cut)
    assert python312.env.download_embedded_python() is False
    assert not python312.dir.exists() and not python312.env.is_python_ready()
    monkeypatch.setattr(zipfile.ZipFile, "extractall", whole)
    assert python312.env.download_embedded_python() is True
    assert python312.env.is_python_ready() and (python312.dir / "python312.dll").exists()
    assert (python312.dir / "Lib" / "site-packages" / python312.env.PROJECT_PTH).exists()
    assert [p.name for p in python312.dir.parent.iterdir()] == ["python312"]


def test_half_a_python_an_older_release_left_is_replaced(python312):
    python312.dir.mkdir()
    (python312.dir / "python.exe").write_text("MZ")
    assert python312.env.download_embedded_python() is True
    assert (python312.dir / "python312.dll").exists() and python312.fetched == ["python", "pip"]


def test_a_built_python_whose_rename_was_refused_is_taken_at_the_next_start(python312, monkeypatch):
    """A scanner that still reads what was just unpacked (Windows)."""
    real = python312.env.os.replace

    def held(src, dst):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(python312.env.os, "replace", held)
    assert python312.env.download_embedded_python() is False
    monkeypatch.setattr(python312.env.os, "replace", real)
    assert python312.env.download_embedded_python() is True
    assert python312.fetched == ["python", "pip"] and python312.env.is_python_ready()


def test_the_embedded_pythons_pip_comes_from_the_pinned_wheel_not_a_script():
    from desktop import python_env
    from desktop.downloads import ARTIFACTS
    assert ARTIFACTS["pip"].url.endswith("-py3-none-any.whl")
    source = (REPO / "desktop" / "python_env.py").read_text(encoding="utf-8")
    assert "get-pip" not in source and "--no-index" in python_env._PIP_FROM_WHEEL


# -- the agents' MCP servers -------------------------------------------------------------

def test_the_launchers_agents_start_only_servers_from_the_tree(tmp_path, monkeypatch):
    import json
    import os
    from desktop import config_manager, db_init, python_env
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    monkeypatch.setattr(python_env, "get_backend_python", lambda: "/the/backends/python")
    backend = tmp_path / "backend"
    backend.mkdir()
    out = backend / "mcp-windows.json"
    config_manager.generate_mcp_config(
        {"ports": {"postgres": 15432, "web": 18000}, "postgres_password": "pw"}, out)
    servers = json.loads(out.read_text(encoding="utf-8"))["mcpServers"]
    assert sorted(servers) == ["assistant", "postgres"]
    assert {s["command"] for s in servers.values()} == {"/the/backends/python"}
    assert servers["postgres"]["args"] == [str(tmp_path / "mcp" / "postgres_server.py")]
    assert servers["assistant"]["args"] == [str(tmp_path / "mcp" / "assistant_server.py")]
    # The assistant's login, never the node's own role
    assert (servers["postgres"]["env"]["DB_USER"], servers["postgres"]["env"]["DB_PASSWORD"]) == (
        db_init.ASSISTANT_ROLE, db_init.assistant_password("pw"))
    if os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600


def test_the_docker_node_writes_the_same_servers_from_its_own_settings(tmp_path, monkeypatch):
    import json
    import sys
    import claude_code_runner
    from config import settings
    from desktop import db_init
    monkeypatch.setattr(claude_code_runner, "MCP_CONFIG_PATH", str(tmp_path / "mcp-docker.json"))
    monkeypatch.setattr(claude_code_runner, "STALE_MCP_CONFIG", tmp_path / "stale" / "mcp-docker.json")
    monkeypatch.setattr(claude_code_runner.os, "geteuid", lambda: 1000)
    claude_code_runner.write_docker_mcp_config()
    servers = json.loads((tmp_path / "mcp-docker.json").read_text(encoding="utf-8"))["mcpServers"]
    backend = Path(claude_code_runner.__file__).resolve().parent
    assert sorted(servers) == ["assistant", "postgres"]
    assert {s["command"] for s in servers.values()} == {sys.executable}
    assert servers["postgres"]["args"] == [str(backend / "mcp" / "postgres_server.py")]
    env = servers["postgres"]["env"]
    assert (env["DB_HOST"], env["DB_NAME"], env["DB_USER"]) == (
        settings.postgres_host, settings.postgres_db, db_init.ASSISTANT_ROLE)
    assert servers["assistant"]["env"]["P2P_IDENTITY_DIR"] == settings.p2p_identity_dir


def test_the_config_an_earlier_release_left_in_the_code_folder_is_removed(tmp_path, monkeypatch,
                                                                         caplog):
    """It holds the database password; a mount that will not let it go is said
    in the log, and the start goes on."""
    import claude_code_runner
    stale = tmp_path / "backend" / "mcp-docker.json"
    stale.parent.mkdir()
    stale.write_text("{}")
    monkeypatch.setattr(claude_code_runner, "MCP_CONFIG_PATH", str(tmp_path / "mcp-docker.json"))
    monkeypatch.setattr(claude_code_runner, "STALE_MCP_CONFIG", stale)
    monkeypatch.setattr(claude_code_runner.os, "geteuid", lambda: 1000)
    claude_code_runner.write_docker_mcp_config()
    assert not stale.exists()
    stale.write_text("{}")
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self == stale:
            raise PermissionError(1, "Operation not permitted", str(self))
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    claude_code_runner.write_docker_mcp_config()
    assert stale.exists() and "delete it on the host" in caplog.text


# -- the Docker image --------------------------------------------------------------------

def _dockerfile(name: str) -> str:
    return (REPO / "backend" / name).read_text(encoding="utf-8")


def test_the_image_installs_its_agent_clis_from_their_lockfiles_only():
    import json
    for name, clis in (("Dockerfile", ("claude-code", "codex")), ("Dockerfile.mac", ("claude-code", "codex"))):
        text = _dockerfile(name)
        assert "npm install" not in text and "@latest" not in text and "nodesource" not in text
        for cli in clis:
            assert f"npm ci --prefix /opt/agents/{cli}" in text
    for cli in ("claude-code", "codex"):
        folder = REPO / "backend" / "agents" / cli
        wanted = json.loads((folder / "package.json").read_text(encoding="utf-8"))["dependencies"]
        assert all(v[0].isdigit() for v in wanted.values()), "an exact version, not a range"
        lock = json.loads((folder / "package-lock.json").read_text(encoding="utf-8"))
        packages = {k: v for k, v in lock["packages"].items() if k}
        assert packages and all(p["integrity"].startswith("sha512-")
                                and p["resolved"].startswith("https://registry.npmjs.org/")
                                for p in packages.values())


def test_every_download_the_image_makes_is_checked_before_it_is_used():
    import re
    for name in ("Dockerfile", "Dockerfile.mac"):
        text = _dockerfile(name)
        assert "| bash" not in text and "| python" not in text
        assert "get-pip" not in text and "/latest/" not in text
        # a target quoted (a shell function's argument) is the same file
        fetched = [target.strip('"') for target in re.findall(r"curl -fsSLo (\S+)", text)]
        for target in fetched:
            assert f'echo "${{' in text and f"  {target}\" | sha256sum -c -" in text, (name, target)


def test_nothing_in_the_image_updates_or_runs_a_cli_as_root_at_start():
    """The image's one entrypoint is root's own copy of node_user.py, run
    isolated: it drops root before the command — the backend — starts."""
    assert not (REPO / "backend" / "entrypoint.sh").exists()
    for name, copy in (("Dockerfile", "COPY"), ("Dockerfile.mac", "COPY --link --chown=0:0 --chmod=644")):
        text = _dockerfile(name)
        assert f"{copy} node_user.py /usr/local/lib/sautium/node_user.py" in text
        assert [line for line in text.splitlines() if line.startswith("ENTRYPOINT")] == [
            'ENTRYPOINT ["python3", "-I", "-S", "/usr/local/lib/sautium/node_user.py"]']
    for compose in COMPOSE_FILES:
        text = (REPO / compose).read_text(encoding="utf-8")
        assert "command: python entrypoint.py" in text and "/root/.cache" not in text
        assert "no-new-privileges:true" in text


COMPOSE_FILES = ("docker-compose.yml", "docker-compose.wsl.yml", "docker-compose.mac.yml",
                 "docker-compose.pi.yml")

# The one database image of every compose file. It moves only as
# docs/RELEASING.md § The database's image says, and this line with it.
DATABASE_IMAGE = "pgvector/pgvector@sha256:38681dc6eaf55308e2a4c6de392d131652dcfac70e1263e35cd9b5ea3fe39782"
_BY_DIGEST = re.compile(r"[a-z0-9][a-z0-9._/-]*(:[\w.-]+)?@sha256:[0-9a-f]{64}")


def _compose_images(text: str) -> dict:
    """{service: (its image, whether it has a build)}, read off the file's lines."""
    services, service, inside = {}, None, False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            inside, service = line.rstrip() == "services:", None
        elif inside and re.fullmatch(r"  [\w-]+:", line.rstrip()):
            service = line.strip()[:-1]
            services[service] = (None, False)
        elif service and re.match(r"    image:", line):
            services[service] = (line.split(":", 1)[1].strip(), services[service][1])
        elif service and re.match(r"    build:", line):
            services[service] = (services[service][0], True)
    return services


def test_every_image_a_node_runs_or_builds_on_is_named_by_its_digest():
    """A registry is trusted for availability, never integrity, and a tag is
    the registry's to move: `pgvector/pgvector:pg18` went from Debian bookworm
    to trixie on 2026-12-08, under datadirs whose text indexes bookworm's
    glibc had ordered. Every image a compose file runs is named by its digest
    (the database's by the one pin), the backend's own build aside; every
    image a build starts from or copies from, and every image a release names,
    too."""
    for compose in COMPOSE_FILES:
        services = _compose_images((REPO / compose).read_text(encoding="utf-8"))
        assert services["postgres"] == (DATABASE_IMAGE, False), compose
        for service, (image, built) in services.items():
            if built:
                # The build's own name, or the release's image the host agent
                # pulled by digest and named so (scripts/host_agent.py)
                assert image in (None, "${SAUTIUM_BACKEND_IMAGE:-sautium-backend:local}"), (compose, service)
            else:
                assert image and _BY_DIGEST.fullmatch(image), (compose, service, image)
    for name in ("Dockerfile", "Dockerfile.mac"):
        stages = set()
        for line in _dockerfile(name).splitlines():
            words = line.split()
            if words and words[0].upper() == "FROM":
                words = [word for word in words[1:] if not word.startswith("--")]
                base = words[0]
                if base not in stages and not re.fullmatch(
                        r"claude-code-a\$\{ASSISTANT_CLI\}-c\$\{CLAUDE_CODE\}", base):
                    assert _BY_DIGEST.fullmatch(base), (name, line)
                if len(words) == 3 and words[1].upper() == "AS":
                    stages.add(words[2])
            elif words and words[0].upper() == "COPY":
                for source in re.findall(r"--from=(\S+)", line):
                    assert source in stages or _BY_DIGEST.fullmatch(source), (name, line)
    named = json.loads((REPO / "desktop" / "release_images.json").read_text(encoding="utf-8"))
    for variant, entry in named["images"].items():
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", entry["digest"]), variant


def test_both_images_fingerprint_with_the_tools_built_in_their_shared_stages():
    """The fingerprint is the content address, made by fpcalc over the node's
    ffmpeg's decode: neither tool is a package of the base (jammy's FFmpeg
    4.4.2 of 2022, never updated), both are built from pinned sources in
    stages the two files share word for word (IMAGE-FFMPEG-1), and every
    stage sits on the one Ubuntu 22.04 the release image runs."""
    release, arm64 = _dockerfile("Dockerfile"), _dockerfile("Dockerfile.mac")
    def bases(text):
        return [line for line in text.splitlines() if line.startswith("FROM ")]
    assert bases(release) == [f"FROM {UBUNTU} AS os", "FROM os AS python", "FROM os AS ffmpeg",
                              "FROM os AS fpcalc", f"FROM {CUDA}"]
    # One base under every stage: the interpreter and the packages are built
    # on the libraries the image runs them on
    assert bases(arm64) == [f"FROM {UBUNTU} AS os", "FROM os AS python", "FROM os AS ffmpeg",
                            "FROM os AS fpcalc", "FROM os AS system",
                            "FROM system AS base", "FROM base AS build", "FROM build AS bytecode",
                            "FROM system AS node", "FROM node AS cli", "FROM node AS codex", "FROM base AS deno",
                            "FROM system AS licences", "FROM system AS notice",
                            "FROM system AS claude-code-a1-c1", "FROM system AS claude-code-a1-c0",
                            "FROM system AS claude-code-a0-c0", "FROM claude-code-a0-c0 AS claude-code-a0-c1",
                            "FROM claude-code-a${ASSISTANT_CLI}-c${CLAUDE_CODE}"]
    def tools(text):
        start = text.index("# -- FFmpeg: the node's ffmpeg and ffprobe")
        return text[start:text.index("\n# -- ", text.index("FROM os AS fpcalc"))]
    assert tools(release) == tools(arm64)
    for text in (release, arm64):
        code = _code(text)
        for package in ("ffmpeg \\", "libchromaprint-tools", "libavcodec", "chromaprint1"):
            assert package not in code.split("FROM os AS fpcalc")[1].split("\nFROM ", 1)[1], package
        for wanted in ("lbzip2", "unidic-lite==1.0.8 && touch /usr/local/etc/mecabrc", "jammy-pgdg main",
                       "pip install --no-index /tmp/${PIP_WHEEL}"):
            assert wanted in text, wanted
    assert "COPY --from=ffmpeg /ffmpeg/usr/local/ /usr/local/\n" in _stages(_code(release))[""]
    assert "COPY --from=fpcalc /fpcalc/usr/local/ /usr/local/\n" in _stages(_code(release))[""]


def _configure(text: str) -> set:
    """The components a configure line of a build names: what it enables and
    disables, its platform's own flags aside"""
    flags = set(re.findall(r"--(?:enable|disable)-[a-z0-9-]+(?:=[a-z0-9_,]+)?", text))
    return flags - {"--enable-cross-compile", "--disable-x86asm"}


def test_the_images_ffmpeg_is_the_macos_tools_build_from_the_same_pins():
    """One FFmpeg for every node that builds its own: the image's stage takes
    the macOS tools' sources (scripts/macos-tools/sources.txt, by URL and
    digest) and their component set — every native decoder and demuxer, the
    encoders, muxers, filters and protocols the node runs — so a pin's move
    is one move, and no format a Mac reads is one a box does not."""
    sources = {}
    for line in (REPO / "scripts" / "macos-tools" / "sources.txt").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, url, sha256 = line.split()
            sources[name] = (url, sha256)
    stage = _stages(_dockerfile("Dockerfile.mac"))["ffmpeg"]
    args = dict(re.findall(r"^ARG (\w+)=(\S+)$", stage, re.MULTILINE))
    for name, version, digest, url in (
            ("ffmpeg", "FFMPEG_VERSION", "FFMPEG_SHA256",
             "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz"),
            ("opus", "OPUS_VERSION", "OPUS_SHA256",
             "https://downloads.xiph.org/releases/opus/opus-${OPUS_VERSION}.tar.gz")):
        assert url in stage, name
        assert (url.replace("${" + version + "}", args[version]), args[digest]) == sources[name], name
    build = (REPO / "scripts" / "macos-tools" / "build.sh").read_text(encoding="utf-8")
    mac = _configure(_code(build[build.index("ff_conf=("):build.index("\n)\n", build.index("ff_conf=("))]))
    linux = _configure(_code(stage[stage.index('ff_conf="'):stage.index("/build/ffmpeg/configure $ff_conf")]))
    assert mac == linux and "--enable-libopus" in linux and "--disable-encoders" in linux
    # every decoder and demuxer: a library's every format is read, only what the node writes is chosen
    assert not {flag for flag in linux if flag.startswith(("--disable-decoders", "--disable-demuxers",
                                                           "--enable-gpl", "--enable-nonfree"))}
    assert {flag for flag in linux if flag.startswith("--disable-decoder=")} == {"--disable-decoder=libopus"}


def test_fpcalcs_ffmpeg_reads_the_nodes_pcm_and_nothing_else():
    """fpcalc is Chromaprint 1.5.1 over FFmpeg 4.4 — the print is its own
    resampler and FFT, which FFmpeg 6 and later moved — built as Ubuntu
    22.04 built its package, static; it reads only the node's ffmpeg's WAV on
    its stdin (provenance._run_piped), so its FFmpeg has the WAV demuxer, the
    five PCM decoders that WAV carries and the pipe, and no decoder of a
    file's bytes."""
    stage = _stages(_dockerfile("Dockerfile.mac"))["fpcalc"]
    args = dict(re.findall(r"^ARG (\w+)=(\S+)$", stage, re.MULTILINE))
    assert args["CHROMAPRINT_VERSION"] == "1.5.1" and args["FPCALC_FFMPEG_VERSION"].startswith("4.4.")
    configure = _configure(_code(stage[stage.index('ff_conf="'):stage.index("./configure $ff_conf")]))
    assert {"--disable-everything", "--disable-autodetect", "--enable-protocol=pipe", "--enable-demuxer=wav",
            "--enable-rdft"} <= configure
    assert {flag for flag in configure if flag.startswith("--enable-") and "=" in flag} == {
        "--enable-protocol=pipe", "--enable-demuxer=wav",
        "--enable-decoder=pcm_u8,pcm_s16le,pcm_s32le,pcm_f32le,pcm_f64le"}
    for flag in ("-DCMAKE_BUILD_TYPE=None", "-DFFT_LIB=avfft", "-DBUILD_SHARED_LIBS=OFF",
                 'export CFLAGS="$(dpkg-buildflags --get CFLAGS)"'):
        assert flag in stage, flag


def test_what_the_tools_stages_build_is_listed_with_its_source():
    """The image's sources artifact holds the source of every copyleft
    component it carries: the stages write what they built — each
    component's version, licence and source tarball by URL and digest, the
    ones they checked, and the configure line it was built with, the very
    words the build ran (a part linked statically can be built and linked
    again from what ships) — where the image's inventory reads it
    (scripts/image_sources.py), and lay in the licence texts."""
    import json
    stages = _stages(_dockerfile("Dockerfile.mac"))
    for name, parts in (("ffmpeg", {"FFmpeg": "FFMPEG", "Opus": "OPUS"}),
                        ("fpcalc", {"Chromaprint": "CHROMAPRINT", "FFmpeg": "FPCALC_FFMPEG"})):
        stage = stages[name]
        args = dict(re.findall(r"^ARG (\w+)=(\S+)$", stage, re.MULTILINE))
        code = _code(stage)
        steps = [step.strip() for step in code[code.rindex("RUN "):].replace("\\\n", " ").split(" && ")]
        # the stage's own words: its configure lines' variables, then the list it writes, run as the build runs them
        script = [step for step in steps if re.match(r"export \w+=|[a-z_]+=", step)]
        written = next(step for step in steps if step.startswith("printf '%s\\n'"))
        script.append(written[:written.index(f'> "$built/{name}.json"')])
        listed = json.loads(subprocess.run(["sh", "-c", " && ".join(script)], env=args, check=True,
                                           capture_output=True, text=True).stdout)
        assert {part["name"]: part["version"] for part in listed} == {
            part: args[f"{arg}_VERSION"] for part, arg in parts.items()}
        for part in listed:
            arg = parts[part["name"]]
            assert part["source"]["sha256"] == args[f"{arg}_SHA256"]
            assert part["source"]["url"] in stage.replace(f"${{{arg}_VERSION}}", args[f"{arg}_VERSION"])
            assert part["copyleft"] == part["licence"].startswith("LGPL")
        # each part's configure line is the one its build ran, every flag of it
        ran = {step for step in steps if re.search(r"(configure|cmake /build/chromaprint) \$", step)}
        assert len(ran) == 2, ran
        for part in listed:
            line = part["configure"]
            assert line.startswith(("./configure --prefix=", "PKG_CONFIG_LIBDIR=/build/opus-prefix/lib/pkgconfig "
                                    "/build/ffmpeg/configure --prefix=", "CFLAGS='")), line
            assert _configure(line) or "-DFFT_LIB=avfft" in line
        configured = {part["name"]: part["configure"] for part in listed}
        for variable, part in {"ffmpeg": {"ff_conf": "FFmpeg", "opus_conf": "Opus"},
                               "fpcalc": {"ff_conf": "FFmpeg", "cp_conf": "Chromaprint"}}[name].items():
            value = re.search(variable + r'="([^"]+)"', " ".join(steps)).group(1)
            assert " ".join(value.split()) in configured[part], (name, variable)
        if name == "fpcalc":
            assert configured["Chromaprint"].endswith(" '-DCMAKE_CXX_STANDARD_LIBRARIES=-lm -lpthread'")
            assert "-DFFMPEG_ROOT=/build/ffmpeg-prefix" in configured["Chromaprint"]
        assert f"/{name}/usr/local/share/doc/{name}" in stage


UBUNTU = "ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb"
CUDA = ("nvidia/cuda:12.2.0-runtime-ubuntu22.04"
        "@sha256:739e0bde7bafdb2ed9057865f53085539f51cbf8bd6bf719f2e114bab321e70e")


def _code(text: str) -> str:
    """A Dockerfile without its comment lines"""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_no_build_of_an_image_rests_on_a_package_archive_without_a_pin():
    """The deadsnakes PPA had no pin and no second source, and two of five
    builds on a Pi failed on its 503 (IMAGE-BUILD-1): no image reads an apt
    source but Ubuntu's and PGDG's (its key checked by digest) — the CUDA
    base's own NVIDIA list is removed before its first apt layer — and every
    base an image starts from outside the file is named by its digest, so a
    base that moves reaches nodes in a release."""
    for name in ("Dockerfile", "Dockerfile.mac"):
        code = _code(_dockerfile(name))
        for banned in ("ppa:", "add-apt-repository", "software-properties-common", "deadsnakes"):
            assert banned not in code, (name, banned)
        # The one source an image adds is PGDG's; the one it removes, the
        # CUDA base's NVIDIA list
        touched = [line.strip() for line in code.splitlines() if "sources.list" in line]
        assert touched == ((["RUN rm /etc/apt/sources.list.d/cuda-ubuntu2204-x86_64.list \\"]
                            if name == "Dockerfile" else [])
                           + ["> /etc/apt/sources.list.d/pgdg.list \\"]), (name, touched)
        assert "jammy-pgdg main" in code
        stages = set()
        for line in code.splitlines():
            if line.startswith("FROM "):
                words = line.split()
                # a base named by the arguments is a stage for every value they take
                named = {words[1].replace("${ASSISTANT_CLI}", a).replace("${CLAUDE_CODE}", c)
                         for a in "01" for c in "01"}
                if not named <= stages:
                    assert len(named) == 1 and "@sha256:" in words[1], (name, line)
                if len(words) == 4:
                    stages.add(words[3])
        # Python's mimetypes reads the system's table: without it the Web
        # UI's fonts are served as text/plain
        assert code.count("    media-types \\\n") == 1, name
    cuda = _stages(_code(_dockerfile("Dockerfile")))[""]
    first_update = cuda.index("apt-get update")
    assert cuda.index("rm /etc/apt/sources.list.d/cuda-ubuntu2204-x86_64.list") < first_update


def test_both_images_build_the_same_interpreter_from_pythons_own_source():
    """CPython from python.org, pinned by digest, in the distributions' own
    shape — PGO + LTO, their built-in modules, linked statically and not
    position-independent — in a stage of its own both files share word for
    word; no readline or gdbm headers, so the interpreter links no GPL
    library."""
    import re
    def stage(text):
        start = text.index(f"FROM {UBUNTU} AS os")
        return text[start:text.index("\n# -- ", text.index("FROM os AS python"))]
    shared = stage(_dockerfile("Dockerfile"))
    assert shared == stage(_dockerfile("Dockerfile.mac"))
    assert "https://www.python.org/ftp/python/${CPYTHON_VERSION}/Python-${CPYTHON_VERSION}.tar.xz" in shared
    assert '"${CPYTHON_SHA256}  /tmp/python.tar.xz" | sha256sum -c -' in shared
    assert re.search(r"ARG CPYTHON_VERSION=3\.11\.\d+\nARG CPYTHON_SHA256=[0-9a-f]{64}\n", shared)
    assert "--enable-optimizations --with-lto" in shared and "--prefix=/usr/local" in shared
    code = _code(shared)
    # Measured on a Raspberry Pi 5 against Ubuntu's own python3.11: static
    # and not position-independent (dpkg's spec files, which leave shared
    # objects alone), with GCC's default LTO partitioning — the whole-unit
    # link took 1.75 GB, the partitioned build about 1 GB — and the modules
    # Debian builds into the interpreter
    assert "--enable-shared" not in code and "rpath" not in code
    assert "CFLAGS=-specs=/usr/share/dpkg/no-pie-compile.specs" in code
    # its relocations all read-only once it has started: no table a call goes through stays writable
    assert 'LDFLAGS="-specs=/usr/share/dpkg/no-pie-link.specs -Wl,-z,relro -Wl,-z,now"' in code
    # the flag must be there to take out — the build stops if configure ever spells it another way — and
    # gone from the Makefile the build runs
    assert code.index("grep -q -- -flto-partition=none Makefile.pre") < code.index(
        "sed -i 's/ -flto-partition=none//g' Makefile.pre Makefile") < code.index(
        "! grep -q -- -flto-partition=none Makefile \\")
    builtins = re.search(r'ARG CPYTHON_BUILTINS="([^"]+)"\n', shared).group(1).split("|")
    assert {"math", "_struct", "array", "_datetime", "itertools", "zlib"} <= set(builtins)
    assert not {"pyexpat", "_elementtree"} & set(builtins)               # they would need the system's expat
    assert 'grep -E "^#(${CPYTHON_BUILTINS})" Modules/Setup' in code
    # what the interpreter records of its build names no spec file: a package compiled later needs no dpkg
    assert "sed -i 's|-specs=/usr/share/dpkg/no-pie-[a-z]*\\.specs||g'" in code
    assert "/usr/local/bin/python3*-config \\" in code
    # and the build checks what it made: the built-in modules, the record, the binary's kind
    for checked in ("<= set(sys.builtin_module_names)", "'specs' not in repr(sysconfig.get_config_vars())",
                    "read(18)[16:18])[0] == 2"):
        assert checked in code, checked
    assert "readline" not in _code(shared) and "gdbm" not in _code(shared)
    # No Tk, so no tkinter package that would be found and fail to import
    assert "tk-dev" not in shared and "rm -rf /usr/local/lib/python3.11/tkinter " in shared
    for name in ("Dockerfile", "Dockerfile.mac"):
        code = _code(_dockerfile(name))
        assert code.count("COPY --from=python /usr/local/ /usr/local/") == 1
        assert "update-alternatives" not in code and "python3.11-" not in code


def test_libtorrent_is_never_left_out_of_an_image_in_silence():
    """Its wheels exist for both architectures: a failed install is a
    download's, and an image without it is a node that finds no peers."""
    for name in ("Dockerfile", "Dockerfile.mac"):
        code = _code(_dockerfile(name))
        assert 'RUN pip install --no-cache-dir "libtorrent>=2.0.15"\n' in code + "\n"
        assert "|| echo" not in code and "|| true" not in code


def _stages(text: str) -> dict:
    """A Dockerfile's text by stage: its name, or "" for the last"""
    stages, name = {}, None
    for line in text.splitlines():
        if line.startswith("FROM "):
            name = line.split(" AS ")[1] if " AS " in line else ""
        if name is not None:
            stages[name] = stages.get(name, "") + line + "\n"
    return stages


def test_the_cpu_image_leaves_its_compilers_in_the_build_stage():
    """No variant of the image carries compilers or the libraries' headers
    (PI-NODE-1 A4: 372 MB of 5.5 GB): the interpreter and pip run in stages
    that have them, and the image takes what they wrote — Python's own
    headers (a few MB) ride along in /usr/local with the interpreter."""
    stages = _stages(_code(_dockerfile("Dockerfile.mac")))
    image = "".join(stages[name] for name in ("os", "system", "node", "cli", "codex", "deno", "licences", "notice", ""))
    for package in ("build-essential", "-dev"):
        assert package in stages["build"] and package in stages["python"], package
        assert package not in image + stages["base"], package
    assert "pip install" not in image + stages["base"]
    assert "COPY --link --from=build /usr/local/lib/python3.11/site-packages" in stages[""]


def test_the_cpu_image_is_its_runtime_laid_in_pieces_that_do_not_rest_on_each_other():
    """A box pulls this image by the digest its release names. The image
    holds nothing of the node's code (every compose file mounts the checkout
    over /app), so a release that moves only code names the same image; and
    each piece is a layer made from a stage of its own (COPY --link), so the
    builder that publishes the images takes it from its cache whatever moved
    under it — a plain COPY gets a new digest whenever a layer under it was
    built again, the same bytes or not (measured: the packages' 230 MB for an
    edit of the entrypoint)."""
    stages = _stages(_code(_dockerfile("Dockerfile.mac")))
    final = stages[""]
    assert final.startswith("FROM claude-code-a${ASSISTANT_CLI}-c${CLAUDE_CODE}\n")
    copies = [line for line in final.splitlines() if line.startswith(("COPY", "ADD"))]
    assert copies and all(line.startswith("COPY --link ") for line in copies), copies
    # nothing is built on the image itself after its system layers: no RUN to rest on what lies under it
    assert "\nRUN " not in final
    assert "COPY . ." not in _dockerfile("Dockerfile.mac")
    # what must be a RUN on the image's own filesystem comes first, the rarest to move lowest
    system = stages["system"]
    assert system.index("libsndfile1") < system.index("postgresql-client-18") < system.index(
        "useradd -m -s /bin/bash agent")
    # each piece from its own stage; the entrypoint, the smallest and the most often moved, from the context
    for source in ("--from=python /usr/local/ /usr/local/",
                   "--from=ffmpeg /ffmpeg/usr/local/ /usr/local/", "--from=fpcalc /fpcalc/usr/local/ /usr/local/",
                   "--from=build /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages",
                   "--from=bytecode /usr/local/lib/sautium/pycache /usr/local/lib/sautium/pycache",
                   "--from=deno /deno/ /usr/local/", "--from=node /usr/local/ /usr/local/",
                   "--from=cli /opt/agents/claude-code/ /opt/agents/claude-code/",
                   "--from=codex /opt/agents/codex/ /opt/agents/codex/",
                   # root's, whoever owned it in the build's context: it runs as root before the node's user
                   "--chown=0:0 --chmod=644 node_user.py /usr/local/lib/sautium/node_user.py"):
        assert f"COPY --link {source}\n" in final, source
    assert "COPY --chown=0:0 agents/claude-code/ /opt/agents/claude-code/\n" in stages["cli"]
    # each agent's CLI in a stage of its own on Node.js: one lockfile's move moves its own layer alone
    assert "COPY --chown=0:0 agents/codex/ /opt/agents/codex/\n" in stages["codex"]
    assert stages["codex"].startswith("FROM node AS codex\n") and "codex" not in stages["cli"]
    assert "/opt/agents/codex/node_modules/.bin" in final.split("ENV PATH=", 1)[1].splitlines()[0]
    # Node.js alone in its stage's /usr/local (it is copied whole): the stage sits on the system, not the interpreter
    assert stages["node"].startswith("FROM system AS node\n")
    # an argument is declared in the stage that uses it, so a variant splits the cache no earlier
    for argument, stage in (("MODELS", "build"), ("ASSISTANT_CLI", "node"), ("ASSISTANT_CLI", "cli"),
                            ("ASSISTANT_CLI", "codex"), ("STREAMING", "deno")):
        assert f"ARG {argument}=1\n" in stages[stage], (argument, stage)
        assert f"ARG {argument}" not in stages["system"] + stages["base"] + final, argument


def test_an_image_without_the_models_installs_the_nodes_packages_alone():
    """MODELS=0 leaves out exactly requirements-ml.txt and torch; every other
    install reads both files in one resolution, and no package is named in
    both."""
    build = _stages(_dockerfile("Dockerfile.mac"))["build"]
    assert 'if [ "${MODELS}" = 1 ]; then' in build
    assert ("pip install --no-cache-dir -r requirements.txt -r requirements-ml.txt; \\\n"
            "    else \\\n        pip install --no-cache-dir -r requirements.txt; \\\n") in build
    assert "pip install --no-cache-dir -r requirements.txt -r requirements-ml.txt" in _dockerfile("Dockerfile")
    for runtime in _RUNTIMES:
        node = _requirements(REPO / "backend" / "requirements.txt", runtime)
        models = _requirements(REPO / "backend" / "requirements-ml.txt", runtime)
        assert not set(node) & set(models), runtime
        assert not {"torch", "transformers", "librosa", "ctranslate2", "sentence-transformers"} & set(node)
    assert "torch" not in _requirements(REPO / "backend" / "requirements-ml.txt", "intel-mac")
    assert "torch" in _requirements(REPO / "backend" / "requirements-ml.txt", "linux-arm")


def test_the_cpu_image_names_a_digest_for_each_architecture_it_builds_on():
    import re
    stages = _stages(_dockerfile("Dockerfile.mac"))
    final = stages["node"] + stages["deno"]
    release = _dockerfile("Dockerfile")
    for tool in ("NODE", "DENO"):
        digests = dict(re.findall(rf"ARG {tool}_SHA256_(ARM64|AMD64)=([0-9a-f]{{64}})\n", final))
        assert set(digests) == {"ARM64", "AMD64"} and digests["ARM64"] != digests["AMD64"]
        # x86-64's is the release image's own download
        version = re.search(rf"ARG {tool}_VERSION=(\S+)", final).group(1)
        assert f"ARG {tool}_VERSION={version}\nARG {tool}_SHA256={digests['AMD64']}\n" in release
    # An architecture with no digest stops the build; a tool left out downloads nothing
    assert final.count("exit 1 ;;") == 2
    assert 'if [ "${ASSISTANT_CLI}" = 1 ]; then' in final and 'if [ "${STREAMING}" = 1 ]; then' in final


def _claude_code_said() -> dict:
    """What the image says of Claude Code for each value of the two
    arguments: the stage the image is built FROM, followed to the system."""
    text = _code(_dockerfile("Dockerfile.mac"))
    stages = _stages(text)
    final = stages[""].splitlines()[0].split()[1]
    said = {}
    for a in "01":
        for c in "01":
            name, env, label = final.replace("${ASSISTANT_CLI}", a).replace("${CLAUDE_CODE}", c), None, None
            while name != "system":
                lines = [line for line in stages[name].splitlines() if line.strip()]
                # metadata alone: a layer here would rest on the system and differ by the arguments
                assert all(line.startswith(("FROM ", "ENV ", "LABEL ")) for line in lines), lines
                for line in lines:
                    if line.startswith("ENV SAUTIUM_CLAUDE_CODE=") and env is None:
                        env = line.split("=", 1)[1]
                    if line.startswith("LABEL org.sautium.claude-code=") and label is None:
                        label = line.split("=", 1)[1]
                name = lines[0].split()[1]
            assert env == label, (a, c)
            said[(a, c)] = env
    return said


def test_a_published_image_carries_no_claude_code_and_says_which_it_is():
    """AGENT-PIN-1 § 5.1: every image a release publishes is built with
    CLAUDE_CODE=0 — Claude Code is never redistributed — and the image says
    what it holds in its environment and its label, the node's one reading."""
    from desktop import release_images
    assert release_images.PUBLISHED == (("CLAUDE_CODE", "0"),)
    assert release_images.LABEL_CLAUDE_CODE == "org.sautium.claude-code"
    assert _claude_code_said() == {("1", "1"): "baked", ("1", "0"): "on-demand",
                                   ("0", "0"): "none", ("0", "1"): "none"}
    text = _dockerfile("Dockerfile.mac")
    # declared before the first stage, for the FROM that names the image's base; each stage that runs
    # on them declares its own
    head = text[:text.index("\nFROM ")]
    assert "\nARG ASSISTANT_CLI=1\nARG CLAUDE_CODE=1\n" in head
    assert "ARG CLAUDE_CODE=1\n" in _stages(text)["cli"]
    # the CUDA image is built where it runs and carries it, and says so the same way
    release = _dockerfile("Dockerfile")
    assert "ENV SAUTIUM_CLAUDE_CODE=baked\n" in release and "LABEL org.sautium.claude-code=baked\n" in release


@pytest.mark.parametrize("assistant, claude_code, installed", [
    ("1", "1", ["npm ci --prefix /opt/agents/claude-code --no-audit --no-fund", "npm cache clean --force"]),
    ("1", "0", []), ("0", "1", []), ("0", "0", []),
])
def test_the_cli_stage_installs_claude_code_only_where_both_arguments_ask(tmp_path, assistant, claude_code,
                                                                          installed):
    """The stage's own RUN, run by a shell with an npm that records what it
    is asked: with CLAUDE_CODE=0 it installs nothing, and the stage holds
    the lockfile alone."""
    import os
    import re
    import shutil
    if shutil.which("sh") is None:
        pytest.skip("no POSIX shell")
    cli = _stages(_code(_dockerfile("Dockerfile.mac")))["cli"]
    command = re.search(r"\nRUN (.*?)(?:\n(?!\s)|\Z)", cli + "\n", re.S).group(1).replace("\\\n", " ")
    record = tmp_path / "asked"
    (tmp_path / "npm").write_text(f'#!/bin/sh\necho "npm $*" >> "{record}"\n')
    (tmp_path / "npm").chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
           "ASSISTANT_CLI": assistant, "CLAUDE_CODE": claude_code}
    subprocess.run(["sh", "-c", command], check=True, env=env)
    assert (record.read_text().splitlines() if record.exists() else []) == installed


def test_the_cli_licences_the_image_carries_are_taken_by_digest():
    """Codex's npm packages carry neither its LICENSE nor its NOTICE, and
    Deno's release zip holds its binary alone: both are fetched from the
    release's own tag and checked by digest (public rule 4: the texts enter
    the image, never the tree); Node.js's comes with its archive."""
    import json
    import re
    stages = _stages(_dockerfile("Dockerfile.mac"))
    codex, deno, final = stages["codex"], stages["deno"], stages[""]
    pin = json.loads((REPO / "backend" / "agents" / "codex" / "package.json").read_text(encoding="utf-8"))
    tag = re.search(r"\nARG CODEX_RELEASE_TAG=(\S+)\n", codex).group(1)
    assert tag == "rust-v" + pin["dependencies"]["@openai/codex"]
    for name in ("LICENSE", "NOTICE"):
        digest = re.search(rf"\nARG CODEX_{name}_SHA256=([0-9a-f]{{64}})\n", codex)
        assert digest, name
        assert (f"curl -fsSLo /opt/agents/codex/{name} \\\n"
                f"            https://raw.githubusercontent.com/openai/codex/${{CODEX_RELEASE_TAG}}/{name} \\\n"
                f'        && echo "${{CODEX_{name}_SHA256}}  /opt/agents/codex/{name}" | sha256sum -c -') in codex
    # laid only where the assistant is
    assert codex.index('if [ "${ASSISTANT_CLI}" = 1 ]; then') < codex.index("curl -fsSLo /opt/agents/codex/LICENSE")
    assert re.search(r"\nARG DENO_LICENSE_SHA256=[0-9a-f]{64}\n", deno)
    assert ("curl -fsSLo /deno/share/doc/deno/LICENSE.md \\\n"
            "            https://raw.githubusercontent.com/denoland/deno/v${DENO_VERSION}/LICENSE.md \\\n"
            '        && echo "${DENO_LICENSE_SHA256}  /deno/share/doc/deno/LICENSE.md" | sha256sum -c -') in deno
    assert deno.index('if [ "${STREAMING}" = 1 ]; then') < deno.index("curl -fsSLo /deno/share/doc/deno/LICENSE.md")
    # the binary in bin, its licence among the image's documents — never a licence on PATH
    assert "extractall('/deno/bin')" in deno and "COPY --link --from=deno /deno/ /usr/local/\n" in final
    assert "&& mv /usr/local/LICENSE /usr/local/share/doc/node/LICENSE \\\n" in stages["node"]


def test_the_image_says_what_it_is_and_where_its_sources_are():
    """A published image is distributed: its notice says where each
    component's licence lies in it and names the artifact that holds its
    GPL and LGPL components' sources — the reference `images build` passes
    (scripts/release.py SOURCES_ARG), substituted in a stage of its own and
    laid in as the last piece; an image built where it runs is given none
    and says so. The licence texts the wheels do not bring lie beside it."""
    stages = _stages(_code(_dockerfile("Dockerfile.mac")))
    notice, final = stages["notice"], stages[""]
    assert notice.startswith("FROM system AS notice\nARG SOURCES_REF=\nCOPY image_notice.txt /tmp/image_notice.txt\n")
    assert ('sed "s|@SOURCES_REF@|${SOURCES_REF:-(none: this image was built on the machine that runs it, and is '
            'not a published one)}|"') in notice
    # a notice whose placeholder is gone, or stayed, is no notice: the build stops
    assert "grep -q '@SOURCES_REF@' /tmp/image_notice.txt" in notice
    assert "! grep -q '@SOURCES_REF@' /notice/NOTICE" in notice
    copies = [line for line in final.splitlines() if line.startswith("COPY")]
    assert copies[-2:] == ["COPY --link --from=licences /licences/ /usr/local/share/doc/sautium/licences/",
                           "COPY --link --from=notice /notice/NOTICE /usr/local/share/doc/sautium/NOTICE"]
    # the argument is the notice stage's alone: no other layer is built again for a reference
    assert [name for name, text in stages.items() if "SOURCES_REF" in text] == ["notice"]
    text = (REPO / "backend" / "image_notice.txt").read_text(encoding="utf-8")
    assert text.count("@SOURCES_REF@") == 1
    # every copyleft library the table knows a wheel or an npm package to carry, or to have linked in, is named
    table = json.loads((REPO / "scripts" / "bundled_libraries.json").read_text(encoding="utf-8"))["libraries"]
    named = [part["project"] for row in table
             for part in (row, *(linked for build in row.get("static", []) for linked in build["linked"]))
             if part["copyleft"]]
    assert len(named) == 10
    flat = " ".join(text.split())
    for project in named:
        assert ("GCC's runtime libraries" if project.startswith("GCC's ") else project.split(" (")[0]) in flat, project
    for said in ("/usr/share/doc/<package>/copyright", "/usr/share/common-licenses/",
                 "/usr/local/lib/python3.11/LICENSE.txt", "/usr/local/share/doc/sautium/licences/",
                 "/usr/local/share/doc/node/LICENSE", "/opt/agents/codex/LICENSE", "/opt/agents/codex/NOTICE",
                 "/usr/local/share/doc/deno/LICENSE.md", "/packages.json", "/ubuntu/", "/pypi/", "/bundled/",
                 "/usr/local/share/doc/ffmpeg/", "/usr/local/share/doc/fpcalc/",
                 "/usr/local/share/doc/sautium/built/"):
        assert said in text, said
    # and so is every copyleft part the image's own stages build
    assert "FFmpeg (in ffmpeg, ffprobe and fpcalc) and Chromaprint" in flat
    spec = importlib.util.spec_from_file_location("sautium_release_script", REPO / "scripts" / "release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    assert release.SOURCES_ARG == "SOURCES_REF"
    assert release.sources_reference("ghcr.io/someone/sautium-node", "m1-a1-s1", "ab" * 32) == (
        "ghcr.io/someone/sautium-node:m1-a1-s1-abababababab-sources")
    # the stage's sed takes what it is given: a name that is no reference's characters never reaches it
    for odd in ("ghcr.io/someone/node&more", "ghcr.io/some|one/node", "ghcr.io/someone/node\nmore", "ghcr.io/a b", ""):
        with pytest.raises(SystemExit, match="no reference an image's notice can name"):
            release.sources_reference(odd, "m1-a1-s1", "ab" * 32)


def test_claude_codes_every_road_to_a_new_binary_is_shut_in_both_images():
    """DISABLE_UPDATES blocks every update path, `claude update` included,
    where DISABLE_AUTOUPDATER stops the background one: the node runs the
    version its release pins."""
    for name in ("Dockerfile", "Dockerfile.mac"):
        code = _code(_dockerfile(name))
        assert "ENV DISABLE_AUTOUPDATER=1\nENV DISABLE_UPDATES=1\n" in code, name
    assert "ENV DISABLE_UPDATES=1\n" in _stages(_code(_dockerfile("Dockerfile.mac")))[""]


def _compose(name: str) -> dict:
    yaml = __import__("pytest").importorskip("yaml")
    return yaml.safe_load((REPO / name).read_text(encoding="utf-8"))


def _mount(volume: str) -> tuple:
    """(source, target) of a short-syntax bind; a source may hold `:` (${X:-y})"""
    rest, last = volume.rsplit(":", 1)
    return tuple(rest.rsplit(":", 1)) if last in ("ro", "rw") else (rest, last)


def _backend(name: str) -> tuple:
    """(environment keys, mount targets, published ports, postgres flags)"""
    spec = _compose(name)["services"]
    backend = spec["backend"]
    return (set(backend["environment"]), {_mount(v)[1] for v in backend["volumes"]},
            set(backend.get("ports", ())), set(spec["postgres"]["command"].split()))


def test_the_arm64_compose_files_are_the_release_file_but_for_what_their_host_needs():
    """docker-compose.mac.yml lacked the release's WAL lines, its peer and
    media ports and its identity mounts; the arm64 files follow the release
    file, short only of what their image or host has none of: CUDA and, on
    Linux, the sessions' own folder. The Codex CLI rides in the CPU image
    too (CODEX-PI-1), behind the agents' variant: its line is off unless
    .env says so, as an image made without it must list no Codex."""
    env, mounts, ports, flags = _backend("docker-compose.yml")
    # The Windows host's file publishes with no address (its portproxy holds
    # 0.0.0.0, e82fa9e3); every other file publishes the same ports on IPv4
    lan_only = {"8800:8000", "${MEDIA_PROXY_PORT:-8830}:${MEDIA_PROXY_PORT:-8830}", "8831:8831"}
    ports = {"0.0.0.0:" + p if p in lan_only else p for p in ports}
    cuda = {"CUDA_VISIBLE_DEVICES", "PYTORCH_CUDA_ALLOC_CONF"}
    # The Linux file runs the backend on the host's network (its own ports,
    # its own port for the Web UI, nothing published) and mounts the host
    # agent's requests folder
    host_network = ({"UVICORN_PORT", "SAUTIUM_HOST_NETWORK", "SAUTIUM_BIRTH_PRESET"},
                    {"/run/sautium/requests"}, set())
    for name, other_mounts, (more_env, more_mounts, their_published) in (
            ("docker-compose.mac.yml", set(), (set(), set(), ports)),
            ("docker-compose.pi.yml", {"/home/agent/.claude/projects"}, host_network)):
        their_env, their_mounts, their_ports, their_flags = _backend(name)
        assert their_env == (env - cuda) | more_env, name
        assert their_mounts == (mounts - other_mounts) | more_mounts, name
        assert _compose(name)["services"]["backend"]["environment"]["CODEX_CLI_ENABLED"] \
            == "${CODEX_CLI_ENABLED:-false}", name
        assert their_ports == their_published, name
        assert {"wal_level=minimal", "max_wal_senders=0", "jit=off", "hnsw.iterative_scan=off",
                "max_connections=250"} <= their_flags, name
        backend = _compose(name)["services"]["backend"]
        assert backend["build"]["dockerfile"] == "Dockerfile.mac" and "deploy" not in backend
    assert flags <= _backend("docker-compose.mac.yml")[3]


def test_the_wsl_compose_file_is_the_release_files_twin():
    """docker-compose.wsl.yml serves the same Windows host from a WSL shell:
    it lacked the release file's registry mount and WAL lines (RELEASE-FIXES-2,
    L-pre-2). The same environment, mounts and Postgres flags, but for the
    identity folder, which this file's nodes keep in their own data bind
    (./backend/data/node_identity) — a mount added over it would start an
    existing node empty of its identity. Its ports are compared without
    their address, e82fa9e3's own decision, held where it was made."""
    env, mounts, ports, flags = _backend("docker-compose.yml")
    their_env, their_mounts, their_ports, their_flags = _backend("docker-compose.wsl.yml")
    assert their_env == env
    assert their_mounts == mounts - {"/app/data/node_identity"}
    assert their_flags == flags
    assert {p.removeprefix("0.0.0.0:") for p in their_ports} == ports


def test_the_linux_arm64_file_binds_and_mounts_by_the_security_rules():
    """Postgres on loopback alone, the Web UI on every address (the phone on
    the Wi-Fi), no host user's home in the container; the Postgres sizing of
    a 16 GB Pi 5 on NVMe; the music folder named, never guessed."""
    spec = _compose("docker-compose.pi.yml")["services"]
    assert spec["postgres"]["ports"] == ["127.0.0.1:5432:5432"]
    assert spec["backend"]["network_mode"] == "host" and "ports" not in spec["backend"]
    sources = [_mount(v)[0] for v in spec["backend"]["volumes"]]
    assert not [s for s in sources if "HOME" in s or "USERPROFILE" in s or "SAUTIUM_WSL_HOME" in s]
    assert "./data/claude" in sources
    assert "${MUSIC_LIBRARY_PATH:?Set MUSIC_LIBRARY_PATH to the music folder in .env}" in sources
    flags = set(spec["postgres"]["command"].split())
    assert {"shared_buffers=${PG_SHARED_BUFFERS:-2GB}",
            "effective_cache_size=${PG_EFFECTIVE_CACHE_SIZE:-8GB}", "random_page_cost=1.1",
            "effective_io_concurrency=200", "checkpoint_timeout=15min"} <= flags
    assert not {"synchronous_commit=off", "fsync=off"} & flags


def test_the_node_reads_no_bytecode_it_cannot_write():
    """/app is read-only to the node (PI-NODE-2A): a .pyc beside its sources
    would be read for as long as its source keeps its mtime. Every image
    interpreter keeps its cache under a prefix of root's, the libraries'
    compiled there at the build, and the image's /app holds no bytecode."""
    for name in ("Dockerfile", "Dockerfile.mac"):
        text = _dockerfile(name)
        assert "ENV PYTHONPYCACHEPREFIX=/usr/local/lib/sautium/pycache" in text
        assert "ENV PYTHONDONTWRITEBYTECODE=1" in text
        assert "CMD curl -f http://127.0.0.1:${UVICORN_PORT:-8000}/healthz || exit 1" in text
    release = _dockerfile("Dockerfile")
    assert release.index("PYTHONPYCACHEPREFIX") < release.index("COPY . .")
    # The CPU image holds no /app at all; its bytecode is compiled in a stage
    # over the very files the image takes — a .pyc names its source's time
    # and size, and the copy keeps both — and both set the prefix
    stages = _stages(_code(_dockerfile("Dockerfile.mac")))
    assert stages["bytecode"].startswith("FROM build AS bytecode\n")
    for stage in (stages["bytecode"], stages[""]):
        assert "ENV PYTHONPYCACHEPREFIX=/usr/local/lib/sautium/pycache\n" in stage
    assert "compileall" in stages["bytecode"] and "compileall" not in stages[""]
    ignored = (REPO / "backend" / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "**/__pycache__/" in ignored and "**/*.pyc" in ignored


def test_no_compose_file_mounts_a_host_users_home():
    """A node that could write the person's own ~/.claude or ~/.codex could
    leave a hook or an MCP command there that runs on the host at their next
    use of the CLI (PI-NODE-2A round 1's H2; B-94): the node's agents keep
    their sign-ins in folders of its own, signed in from the Web UI. Every
    folder the node writes is the checkout's; each agent folder is one the
    entrypoint hands over as a tree, and from where it accepts it."""
    import node_user
    agents = {"docker-compose.yml": {"./data/claude", "./data/claude_sessions", "./data/codex"},
              "docker-compose.wsl.yml": {"./data/claude", "./data/claude_sessions", "./data/codex"},
              "docker-compose.mac.yml": {"./data/claude", "./data/claude_sessions", "./data/codex"},
              "docker-compose.pi.yml": {"./data/claude", "./data/codex"}}
    for name in COMPOSE_FILES:
        backend = _compose(name)["services"]["backend"]
        writable = {}
        for volume in backend["volumes"]:
            source, target = _mount(volume)
            if not volume.endswith(":ro"):
                writable[source] = target
        assert all(source.startswith("./") and ".." not in source.split("/") for source in writable), (name, writable)
        at_agents = {s for s, t in writable.items() if t.startswith(node_user.AGENT_HOMES)}
        assert at_agents == agents[name], name
        for source in at_agents:
            target = writable[source]
            assert any(target == tree or target.startswith(tree + "/") for tree in node_user.NODE_TREES), target
            assert source[1:].endswith(node_user.AGENT_SOURCES), source


# -- a power cut (POWER-CUT-1) ------------------------------------------------------------

def _laid(tmp_path, monkeypatch):
    """Stage 1 whose stand-in pip lays the files in: two packages, each of
    them too big for its record on an NTFS disk."""
    import zipfile

    from tests.power_cut import wheel
    (tmp_path / "wheels").mkdir()
    entries = []
    stand = _Stage1(tmp_path, monkeypatch, [])
    for name in ("alpha", "beta"):
        data = wheel(tmp_path / "wheels", name, "1.0",
                     {f"{name}/__init__.py": f"NAME = {name!r}\n" + "# more\n" * 500}).read_bytes()
        entries.append(_entry(name, "1.0", data))
        stand.serve(entries[-1], data)
    stand.core = entries
    stand.lays = lambda file, site: zipfile.ZipFile(file).extractall(site)
    return stand


def _names(cmd: list) -> list:
    return [Path(f).name.split("-")[0] for f in cmd[cmd.index("--quiet") + 1:]]


def test_the_core_is_on_the_disk_before_the_record_vouches_for_it(tmp_path, monkeypatch):
    from tests.power_cut import Disk
    stand = _laid(tmp_path, monkeypatch)
    disk = Disk(monkeypatch)
    assert stand.manager._ensure_backend_deps() is None
    assert stand.manager._deps_marker(stand.python).exists()
    assert disk.unwritten(stand.site / "alpha") == disk.unwritten(stand.site / "beta") == []


def test_a_pip_the_light_went_out_under_has_its_packages_laid_again(tmp_path, monkeypatch):
    """pip renames a package into place before its files are on the disk, and
    calls it installed by its folder's name: the next start laid in what was
    missing and vouched for the zeros of the rest (until 2026-12-29)."""
    from tests.power_cut import PowerCut, zeros
    stand = _laid(tmp_path, monkeypatch)
    lays = stand.lays

    def goes_out(file, site):
        lays(file, site)
        for path in site.glob("alpha*/*"):
            zeros(path)
        raise PowerCut(file)
    stand.lays = goes_out
    with pytest.raises(PowerCut):
        stand.manager._ensure_backend_deps()
    assert stand.installed == {"alpha": "1.0"} and not stand.manager._deps_marker(stand.python).exists()
    stand.lays = lays
    assert stand.manager._ensure_backend_deps() is None
    assert _names(stand.installs()[-1]) == ["alpha", "beta"]
    assert (stand.site / "alpha" / "__init__.py").read_text().startswith("NAME = 'alpha'")
    assert "Name: alpha" in (stand.site / "alpha-1.0.dist-info" / "METADATA").read_text()
    assert stand.manager._ensure_backend_deps() is None and len(stand.installs()) == 2


def test_a_second_cut_leaves_what_the_first_one_did(tmp_path, monkeypatch):
    """A Mac's launcher runs from the folder that is mended: what was left of a
    package was removed before pip, and a pip cut too left the launcher without
    it, and nobody to start the next try (until 2026-12-29)."""
    from tests.power_cut import PowerCut, zeros
    stand = _laid(tmp_path, monkeypatch)
    assert stand.manager._ensure_backend_deps() is None
    zeros(stand.site / "alpha" / "__init__.py")
    (stand.site / "alpha" / "whole.py").write_text("USED = 1\n")
    stand.manager._doubt_the_core()
    lays = stand.lays

    def goes_out(file, site):
        raise PowerCut(file)
    stand.lays = goes_out
    with pytest.raises(PowerCut):
        stand.manager._ensure_backend_deps()
    assert (stand.site / "alpha" / "whole.py").read_text() == "USED = 1\n"
    stand.lays = lays
    assert stand.manager._ensure_backend_deps() is None
    assert _names(stand.installs()[-1]) == ["alpha"]
    assert (stand.site / "alpha" / "__init__.py").read_text().startswith("NAME = 'alpha'")


def _own_pip(stand) -> None:
    """The stand's runtime gets this interpreter's pip, and it is the one run."""
    import shutil
    pip = Path(pytest.importorskip("pip").__file__).parent
    shutil.copytree(pip, stand.site / "pip", ignore=shutil.ignore_patterns("__pycache__"))
    stand.real_pip = True


def test_pip_lays_the_core_in_beside_packages_full_of_zeros(tmp_path, monkeypatch):
    """pip's own rich imports `attr` and its urllib3 `brotli` where they find
    them. A node of 0.3.25 cut during pip: nothing names what pip was at, `attr`
    of zeros counts as installed, and each start ended on "source code string
    cannot contain null bytes". Now pip lays the rest, the backend ends on the
    damaged one, and the start after that has it whole."""
    from tests.power_cut import wheel, zeros
    stand = _laid(tmp_path, monkeypatch)
    (tmp_path / "more").mkdir()
    for name, package in (("attrs", "attr"), ("brotli", "brotli")):
        data = wheel(tmp_path / "more", name, "1.0", {f"{package}/__init__.py": "# more\n" * 500}).read_bytes()
        stand.core.append(_entry(name, "1.0", data)._replace(top_level=(package,)))
        stand.serve(stand.core[-1], data)
    whole = stand.core
    _own_pip(stand)
    stand.core = whole[2:]
    assert stand.manager._ensure_backend_deps() is None
    stand.manager._deps_marker(stand.python).unlink()
    zeros(stand.site / "attr" / "__init__.py")
    zeros(stand.site / "brotli" / "__init__.py")
    stand.core = whole
    assert stand.manager._ensure_backend_deps() is None
    assert (stand.site / "alpha" / "__init__.py").exists() and (stand.site / "beta" / "__init__.py").exists()
    stand.manager._doubt_the_core()
    assert stand.manager._ensure_backend_deps() is None
    assert (stand.site / "attr" / "__init__.py").read_text() == "# more\n" * 500


def test_an_old_copy_of_the_models_goes_beside_a_package_full_of_zeros(tmp_path, monkeypatch):
    """Its removal is a pip too, and ended on the zeros of `attr`: no record
    was written, so nothing doubted the package, at any start."""
    import zipfile

    from tests.power_cut import wheel, zeros
    stand = _laid(tmp_path, monkeypatch)
    (tmp_path / "more").mkdir()
    data = wheel(tmp_path / "more", "attrs", "1.0", {"attr/__init__.py": "# more\n" * 500}).read_bytes()
    stand.core.append(_entry("attrs", "1.0", data))
    stand.serve(stand.core[-1], data)
    _own_pip(stand)
    assert stand.manager._ensure_backend_deps() is None
    zipfile.ZipFile(wheel(tmp_path / "more", "torch", "2.11.0", {"torch/__init__.py": "T = 1\n"})).extractall(stand.site)
    stand.manager._deps_marker(stand.python).unlink()
    zeros(stand.site / "attr" / "__init__.py")
    assert stand.manager._ensure_backend_deps() is None
    assert not (stand.site / "torch").exists() and stand.manager._deps_marker(stand.python).exists()
    stand.manager._doubt_the_core()
    assert stand.manager._ensure_backend_deps() is None
    assert (stand.site / "attr" / "__init__.py").read_text() == "# more\n" * 500


def test_pip_kept_from_the_packages_still_replaces_the_version_that_is_there(tmp_path, monkeypatch):
    from tests.power_cut import wheel
    stand = _laid(tmp_path, monkeypatch)
    _own_pip(stand)
    assert stand.manager._ensure_backend_deps() is None
    (tmp_path / "more").mkdir()
    data = wheel(tmp_path / "more", "alpha", "2.0", {"alpha/new.py": "N = 2\n"}).read_bytes()
    stand.core = [_entry("alpha", "2.0", data), stand.core[1]]
    stand.serve(stand.core[0], data)
    assert stand.manager._ensure_backend_deps() is None
    assert [p.name for p in (stand.site / "alpha").iterdir()] == ["new.py"]
    assert not (stand.site / "alpha-1.0.dist-info").exists() and (stand.site / "alpha-2.0.dist-info").exists()


def test_a_cut_as_the_wheels_go_downloads_none_again(tmp_path, monkeypatch):
    """They went before the word that pip is at work did: the next start took
    every package for one a cut had left, and fetched the whole core again."""
    import shutil

    from tests.power_cut import PowerCut
    stand = _laid(tmp_path, monkeypatch)
    remove, cuts = shutil.rmtree, [1]

    def goes_out(path, *args, **kwargs):
        remove(path, *args, **kwargs)
        if Path(path).name == "core-wheels" and cuts:
            raise PowerCut(cuts.pop())
    monkeypatch.setattr(shutil, "rmtree", goes_out)
    with pytest.raises(PowerCut):
        stand.manager._ensure_backend_deps()
    assert stand.manager._ensure_backend_deps() is None
    assert len(stand.installs()) == 1 and stand.manager._deps_marker(stand.python).exists()


def test_a_package_is_whole_by_its_own_record(tmp_path):
    """A script lies outside the folder, where pip put it; a package whose
    RECORD is gone or does not read is not whole. No file is read at once:
    one of the CUDA build's is over a gigabyte."""
    import tracemalloc
    import zipfile

    from desktop.python_env import holed
    from tests.power_cut import wheel, zeros
    entries = [_entry(name, "1.0", name.encode()) for name in ("alpha", "beta", "gamma", "never")]
    for e in entries[:3]:
        zipfile.ZipFile(wheel(tmp_path, e.name, "1.0", {f"{e.name}/big.bin": "x" * (24 << 20)})).extractall(tmp_path)
    with open(tmp_path / "alpha-1.0.dist-info" / "RECORD", "a") as f:
        f.write("../../../bin/alpha,sha256=47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU,0\n")
    (tmp_path / "beta-1.0.dist-info" / "RECORD").unlink()
    zeros(tmp_path / "gamma-1.0.dist-info" / "RECORD")
    tracemalloc.start()
    try:
        assert [e.name for e in holed(tmp_path, entries)] == ["beta", "gamma", "never"]
        assert tracemalloc.get_traced_memory()[1] < 12 << 20
    finally:
        tracemalloc.stop()


def test_a_backend_that_ends_at_its_start_has_its_damaged_package_laid_again(tmp_path, monkeypatch, caplog):
    """A node of 0.3.25 or before: the record vouches for a file full of
    zeros, the backend ends on its import, and each start did the same."""
    from tests.power_cut import zeros
    stand = _laid(tmp_path, monkeypatch)
    assert stand.manager._ensure_backend_deps() is None
    stand.manager._doubt_the_core()                              # ended on something else: all is whole
    assert stand.manager._ensure_backend_deps() is None and len(stand.installs()) == 1

    zeros(stand.site / "beta" / "__init__.py")
    assert stand.manager._ensure_backend_deps() is None and len(stand.installs()) == 1
    stand.manager._doubt_the_core()
    assert "Damaged on the disk, and laid again by the next start: beta 1.0" in caplog.text
    assert stand.manager._ensure_backend_deps() is None
    assert _names(stand.installs()[-1]) == ["beta"]
    assert (stand.site / "beta" / "__init__.py").read_text().startswith("NAME = 'beta'")

    stand.core = stand.core[:1]                                  # a record of another release's core
    zeros(stand.site / "alpha" / "__init__.py")
    stand.manager._doubt_the_core()
    assert stand.manager._deps_marker(stand.python).exists()     # says nothing of this one


def test_a_wheels_partial_loses_the_tail_a_power_cut_left_as_zeros(tmp_path, monkeypatch):
    """Continued as it was, the whole of it was refused, and stage 1 said the
    server's file is not the lock's (until 2026-12-29)."""
    from desktop import config_manager, downloads
    from tests.power_cut import Disk, zeros
    monkeypatch.setattr(config_manager, "TAIL", 100_000)
    server = _Wheels({})
    try:
        data = bytes(range(256)) * 4000
        big = server.entry("big", data)
        part = tmp_path / (big.filename + ".part")
        part.write_bytes(data[:300_000])
        zeros(part, 90_000)
        disk = Disk(monkeypatch)
        [got] = downloads.fetch_wheels([big], tmp_path)
        assert got.read_bytes() == data and server.asked == [(f"/{big.filename}", "bytes=200000-")]
        assert disk.unwritten(tmp_path) == []           # its size vouches for it at the next start
    finally:
        server.close()


def test_a_power_cut_as_python_gets_its_folder_leaves_it_whole(python312, monkeypatch):
    import zipfile

    from tests.power_cut import Disk, PowerCut
    fetch = python312.env.fetch

    def bigger(name, dest, progress=None):
        fetch(name, dest, progress)
        with zipfile.ZipFile(dest, "a") as z:
            z.writestr("python312.zip", b"PK" * 5000)
    monkeypatch.setattr(python312.env, "fetch", bigger)
    disk = Disk(monkeypatch)
    disk.dies_at = "python312"
    with pytest.raises(PowerCut):
        python312.env.download_embedded_python()
    disk.comes_back(python312.dir.parent)
    assert python312.env.download_embedded_python() is True
    assert (python312.dir / "python312.zip").read_bytes() == b"PK" * 5000
