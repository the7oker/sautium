"""The locks a launcher installs from (desktop/locks.py, made by
desktop/lock_split.py at release time; FIRST-RUN-1): one per platform, made
from the requirements files as they are now, the core and the model stack
apart — no package and no top-level name in both, no .pth in the stack —
every requirement satisfied by its locked version, and the two Windows
variants alike in their core byte for byte. Offline."""

import ast
import hashlib
import json
import sys
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from desktop import lock_split, locks

REPO = Path(__file__).resolve().parent.parent

_ENV = {
    "win32": {"sys_platform": "win32", "platform_system": "Windows", "os_name": "nt"},
    "darwin": {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix"},
}


def _lock(variant: str) -> dict:
    return locks.load(variant)


def test_every_platform_variant_has_its_lock():
    """A release carries all four: the macOS two are made on a Mac (the
    paste in docs/RELEASING.md), the Windows two on Windows."""
    missing = [v for v in locks.VARIANTS if not (locks.LOCKS_DIR / f"{v}.json").exists()]
    assert missing == [], f"no lock for {missing}: make it as docs/RELEASING.md › The package locks says"
    assert set(lock_split.VARIANTS) == set(locks.VARIANTS)


@pytest.mark.parametrize("variant", locks.VARIANTS)
def test_a_lock_was_made_from_the_requirements_files_as_they_are(variant):
    """A requirements file edited without new locks fails here."""
    path = locks.LOCKS_DIR / f"{variant}.json"
    if not path.exists():
        pytest.skip(f"{variant}'s lock is not made yet (test_every_platform_variant_has_its_lock)")
    lock = _lock(variant)
    spec = lock_split.VARIANTS[variant]
    assert lock["variant"] == variant
    assert set(lock["requirements"]) == set(spec["core"] + spec["ml"])
    stale = [f for f, digest in lock["requirements"].items()
             if digest != lock_split.requirements_digest(REPO / f)]
    assert stale == [], f"{variant}'s lock predates a change to {stale}: make it again"
    assert lock["made_with"]["python"].startswith("3.12.")


@pytest.mark.parametrize("variant", locks.VARIANTS)
def test_the_core_and_the_model_stack_share_nothing(variant):
    path = locks.LOCKS_DIR / f"{variant}.json"
    if not path.exists():
        pytest.skip(f"{variant}'s lock is not made yet")
    lock = _lock(variant)
    core, ml = locks.entries(lock, "core"), locks.entries(lock, "ml")
    assert {locks.canon(e.name) for e in core} & {locks.canon(e.name) for e in ml} == set()
    assert {n for e in core for n in e.top_level} & {n for e in ml for n in e.top_level} == set()
    # The stack's folder joins sys.path by a pointer, which runs no .pth inside it
    assert [e.name for e in ml if e.pth] == []
    names = [locks.canon(e.name) for e in core + ml]
    assert len(names) == len(set(names))
    if variant == "macos-x86_64":
        assert ml == []
    else:
        assert {"torch", "transformers", "sentence-transformers"} <= {locks.canon(e.name) for e in ml}


@pytest.mark.parametrize("variant", locks.VARIANTS)
def test_every_requirement_is_satisfied_by_its_locked_version(variant):
    path = locks.LOCKS_DIR / f"{variant}.json"
    if not path.exists():
        pytest.skip(f"{variant}'s lock is not made yet")
    lock = _lock(variant)
    spec = lock_split.VARIANTS[variant]
    env = dict(_ENV[spec["os"]], platform_machine=spec["machine"], python_version="3.12",
               python_full_version=lock["made_with"]["python"],
               platform_python_implementation="CPython", implementation_name="cpython")
    versions = {locks.canon(p["name"]): p["version"] for p in lock["packages"]}
    wrong = []
    for f in spec["core"] + spec["ml"]:
        for line in (REPO / f).read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            req = Requirement(line)
            if req.marker is not None and not req.marker.evaluate(env):
                continue
            have = versions.get(locks.canon(req.name))
            if have is None or not req.specifier.contains(have, prereleases=True):
                wrong.append(f"{f}: {line} — locked {have}")
    assert wrong == []


def test_the_two_windows_variants_share_their_core_byte_for_byte():
    cpu, cuda = _lock("win-amd64-cpu"), _lock("win-amd64-cu126")
    assert locks.entries(cpu, "core") == locks.entries(cuda, "core")
    assert {e.name for e in locks.entries(cpu, "ml")} == {e.name for e in locks.entries(cuda, "ml")}
    assert all("+cu126" in e.version for e in locks.entries(cuda, "ml")
               if e.name in ("torch", "torchvision", "torchaudio"))


def test_every_wheel_is_named_by_https_and_a_sha256():
    for variant in locks.VARIANTS:
        path = locks.LOCKS_DIR / f"{variant}.json"
        if not path.exists():
            continue
        for p in _lock(variant)["packages"]:
            assert p["url"].startswith("https://") and p["filename"].endswith(".whl"), p
            assert len(p["sha256"]) == 64 and p["size"] > 0 and p["unpacked"] > 0, p


def test_the_lock_tool_picks_wheels_for_the_apps_macos_floor():
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_macos_probe", REPO / "desktop" / "build_macos.py")
    source = spec.loader.get_source("build_macos_probe")
    floor = next(node.value.value for node in ast.walk(ast.parse(source))
                 if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "MIN_MACOS")
    assert lock_split.MIN_MACOS == floor == "14.0"


def test_a_tiers_prewarm_set_is_the_profiles():
    sys.path.insert(0, str(REPO / "backend"))
    import hardware_profile
    from model_cache import MODEL_OF
    for tier, keys in hardware_profile._PREWARM.items():
        assert set(locks.PREWARM_MODELS[tier]) == {MODEL_OF[k] for k in keys}, tier


def test_pandas_is_in_no_requirement_and_no_module_imports_it():
    """It came with the earliest requirements and nothing used it: 3 k files
    and 72 MB of a first run (FIRST-RUN-1 § 1.3)."""
    for f in ("backend/requirements.txt", "backend/requirements-ml.txt", "desktop/requirements.txt"):
        names = {locks.canon(Requirement(line.split("#", 1)[0].strip()).name)
                 for line in (REPO / f).read_text(encoding="utf-8").splitlines()
                 if line.split("#", 1)[0].strip()}
        assert "pandas" not in names, f
    importers = []
    for tree in ("backend", "desktop", "mcp"):
        for path in (REPO / tree).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "pandas" for a in node.names):
                    importers.append(str(path.relative_to(REPO)))
                elif (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
                      and node.module.split(".")[0] == "pandas"):
                    importers.append(str(path.relative_to(REPO)))
    assert importers == []


# -- the tool's own reading --------------------------------------------------------------

def test_a_requirements_files_digest_is_the_same_whatever_its_line_endings(tmp_path):
    lf, crlf = tmp_path / "lf.txt", tmp_path / "crlf.txt"
    lf.write_bytes(b"torch==2.12.0\nnumpy>=1\n")
    crlf.write_bytes(b"torch==2.12.0\r\nnumpy>=1\r\n")
    assert lock_split.requirements_digest(lf) == lock_split.requirements_digest(crlf) \
        == hashlib.sha256(b"torch==2.12.0\nnumpy>=1\n").hexdigest()


def test_a_wheels_top_level_names_and_pth_are_read_from_its_directory(tmp_path):
    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("demo/__init__.py", "x = 1\n")
        zf.writestr("demo_helper.py", "y = 2\n")
        zf.writestr("demo-hook.pth", "import demo\n")
        zf.writestr("demo-1.0.dist-info/METADATA", "Name: demo\n")
        zf.writestr("demo-1.0.data/purelib/demo_extra/__init__.py", "")
        zf.writestr("demo-1.0.data/scripts/demo-cli", "#!python\n")
    unpacked, names, pth = lock_split._top_level(wheel)
    assert names == ["demo", "demo-hook.pth", "demo_extra", "demo_helper.py"]
    assert pth == ["demo-hook.pth"]
    assert unpacked == len("x = 1\n") + len("y = 2\n") + len("import demo\n") + len("Name: demo\n") \
        + len("#!python\n")


def test_a_partitions_hash_is_its_wheels_whatever_their_order():
    a = locks.Entry("a", "1", "core", "a.whl", "https://x/a.whl", "0" * 64, 1, 1, ("a",), ())
    b = locks.Entry("b", "2", "core", "b.whl", "https://x/b.whl", "1" * 64, 1, 1, ("b",), ())
    assert locks.partition_hash([a, b]) == locks.partition_hash([b, a])
    assert locks.partition_hash([a]) != locks.partition_hash([a._replace(sha256="2" * 64)])


def test_the_lock_tool_refuses_a_platform_it_cannot_read_markers_for(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(lock_split.Refused, match="made on win32"):
        lock_split.make("win-amd64-cpu", REPO, tmp_path)
    json.dumps(lock_split.VARIANTS)          # the variants' table is plain data


def test_the_macos_paste_carries_this_trees_files_and_is_one_bash_script(tmp_path):
    """docs/RELEASING.md › The package locks: the paste the maintainer runs on
    his Mac. Its files are this tree's, byte for byte as git checks them out
    on a Mac (LF), and bash reads it whole."""
    import shutil
    import subprocess
    sys.path.insert(0, str(REPO / "scripts"))
    import macos_locks_paste
    text = macos_locks_paste.paste()
    for rel in macos_locks_paste.CARRIED:
        data = (REPO / rel).read_bytes().replace(b"\r\n", b"\n")
        assert f"<<'SAUTIUM_FILE_END'\n{data.decode()}SAUTIUM_FILE_END\n" in text, rel
        assert hashlib.sha256(data).hexdigest() in text, rel
    assert text.startswith("bash <<'SAUTIUM_MACOS_LOCKS'\n") and text.endswith("SAUTIUM_MACOS_LOCKS\n")
    assert "set -euo pipefail" in text and "trap 'rm -rf \"$S\"' EXIT" in text
    if shutil.which("bash"):
        script = tmp_path / "paste.sh"
        script.write_text(text, encoding="utf-8", newline="\n")
        assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
