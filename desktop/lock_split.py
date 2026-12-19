"""Make a platform's lock (backend/locks/<variant>.json) from the requirements
files: run at release time, on the platform itself, whenever a requirements
file changed (docs/RELEASING.md). What it writes is what every launcher of
that platform installs (desktop/locks.py): no resolver runs on a user's
machine.

    python desktop/lock_split.py <variant> [--repo DIR] [--work DIR]

Standard library only, pip as a subprocess with no configuration of the
machine's: it runs from a bare Python 3.12, the backend runtime's minor —
on a Mac from a paste, with no checkout.

1. pip resolves the core alone (backend/requirements.txt; on a Mac with
   desktop/requirements.txt, whose runtime the backend shares) and then the
   core with the model stack (backend/requirements-ml.txt): its `--dry-run
   --report`, stable since pip 22.2. On Windows the PyTorch trio comes from
   the variant's own index (CUDA 12.6 or the processor's), every other
   package from PyPI.
2. A core package the joint set takes at another version is refused, named
   with both versions: a core that depended on the model stack being there
   would break on the machine where it is not yet. The fix is a floor or pin
   in the core's file.
3. The core is the core-alone set; the model stack is the rest of the joint
   one, except a package that carries a .pth (setuptools' distutils hook),
   which goes to the core — the stack's folder joins sys.path by a pointer,
   which runs no .pth inside it.
4. Every wheel is downloaded once (pip's own TLS), checked against the
   digest the index gave, and read for its sizes and its top-level names; a
   top-level name in both partitions is refused.

A Mac makes both macOS locks: wheels are picked for macOS 14 (MIN_MACOS,
the app's floor, desktop/build_macos.py) whatever the Mac runs, and the
requirements' markers are read for the variant's processor.
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path

MIN_MACOS = "14.0"
TRIO = ("torch", "torchvision", "torchaudio")
CORE = ("backend/requirements.txt",)
DESKTOP = ("desktop/requirements.txt",)
ML = ("backend/requirements-ml.txt",)

VARIANTS = {
    "win-amd64-cu126": {"os": "win32", "machine": "AMD64", "core": CORE, "ml": ML,
                        "torch_index": "https://download.pytorch.org/whl/cu126"},
    "win-amd64-cpu": {"os": "win32", "machine": "AMD64", "core": CORE, "ml": ML,
                      "torch_index": "https://download.pytorch.org/whl/cpu"},
    "macos-arm64": {"os": "darwin", "machine": "arm64", "core": CORE + DESKTOP, "ml": ML,
                    "torch_index": None},
    # PyTorch publishes no macOS x86_64 wheel past 2.2.2: no model stack
    "macos-x86_64": {"os": "darwin", "machine": "x86_64", "core": CORE + DESKTOP, "ml": (),
                     "torch_index": None},
}

# pip with the markers read for another processor: the one way pip resolves
# for an Intel Mac on an Apple-silicon one (its --platform picks the wheels,
# never the markers)
_PIP_AS = ("import platform, sys; machine = sys.argv.pop(1); platform.machine = lambda: machine; "
           "from pip._internal.cli.main import main; sys.exit(main())")


class Refused(SystemExit):
    pass


def requirements_digest(path: Path) -> str:
    """A requirements file's SHA-256, the same whatever line endings its
    checkout has."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _canon(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


class Pip:
    def __init__(self, variant: dict, work: Path):
        self.work = work
        self.cross = variant["os"] == "darwin" and platform.machine() != variant["machine"]
        self.machine = variant["machine"]
        self.target = []
        if variant["os"] == "darwin":
            self.target = ["--platform", f"macosx_{MIN_MACOS.replace('.', '_')}_{variant['machine']}",
                           "--python-version", "3.12", "--implementation", "cp", "--abi", "cp312"]
        self.env = dict(os.environ, PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
                        PIP_CACHE_DIR=str(work / "pip-cache"), PIP_NO_INPUT="1")
        self.env.pop("PIP_INDEX_URL", None)
        self.env.pop("PIP_EXTRA_INDEX_URL", None)
        self.env.pop("PIP_FIND_LINKS", None)

    def __call__(self, *args) -> str:
        head = ([sys.executable, "-I", "-c", _PIP_AS, self.machine] if self.cross
                else [sys.executable, "-I", "-m", "pip"])
        p = subprocess.run([*head, *args], capture_output=True, text=True, env=self.env, cwd=self.work)
        if p.returncode != 0:
            raise Refused(f"pip {' '.join(args[:3])} failed:\n{p.stdout[-2000:]}\n{p.stderr[-3000:]}")
        return p.stdout

    def report(self, label: str, *args) -> dict:
        out = self.work / f"{label}.json"
        self("install", "--dry-run", "--ignore-installed", "--only-binary=:all:", "--quiet",
             *self.target, "--report", str(out), *args)
        return {_canon(i["metadata"]["name"]): i for i in json.loads(out.read_text("utf-8"))["install"]}

    def version(self) -> str:
        return self("--version").split()[1]


def _filename(url: str) -> str:
    return urllib.parse.unquote(url.split("#", 1)[0].rsplit("/", 1)[-1])


def _sha256_of(item: dict) -> str:
    info = item["download_info"]
    hashes = info.get("archive_info", {}).get("hashes", {})
    if "sha256" in hashes:
        return hashes["sha256"]
    legacy = info.get("archive_info", {}).get("hash", "")
    return legacy.split("=", 1)[1] if legacy.startswith("sha256=") else ""


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _top_level(wheel: Path) -> tuple:
    """(bytes once laid in, top-level names, .pth files among them): the
    zip's directory read, *.dist-info aside, a *.data's purelib and platlib
    counted where they land."""
    unpacked, names = 0, set()
    with zipfile.ZipFile(wheel) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            unpacked += info.file_size
            parts = info.filename.split("/")
            if parts[0].endswith(".dist-info"):
                continue
            if parts[0].endswith(".data"):
                if len(parts) > 3 and parts[1] in ("purelib", "platlib"):
                    names.add(parts[2])
                continue
            names.add(parts[0])
    return unpacked, sorted(names), sorted(n for n in names if n.endswith(".pth"))


def make(variant_name: str, repo: Path, work: Path) -> dict:
    variant = VARIANTS[variant_name]
    if sys.platform != variant["os"]:
        raise Refused(f"{variant_name} is made on {variant['os']}, not on {sys.platform}: "
                      "pip reads the requirements' markers for the machine it runs on")
    if sys.version_info[:2] != (3, 12):
        raise Refused(f"run it with Python 3.12, the backend runtime's (this is {platform.python_version()})")
    pip = Pip(variant, work)
    core_files = [repo / f for f in variant["core"]]
    ml_files = [repo / f for f in variant["ml"]]
    core = pip.report("core", *(a for f in core_files for a in ("-r", str(f))))
    joint, trio_urls = core, {}
    if ml_files:
        extra = []
        if variant["torch_index"]:
            from pip._vendor.packaging.requirements import Requirement
            pins = []
            for f in ml_files:
                for line in f.read_text("utf-8").splitlines():
                    line = line.split("#", 1)[0].strip()
                    if line and _canon(Requirement(line).name) in TRIO:
                        req = Requirement(line)
                        pins.append(f"{req.name}{req.specifier}")
            trio = pip.report("trio", "--no-deps", "--index-url", variant["torch_index"], *pins)
            trio_dir = work / "trio"
            pip("download", "--no-deps", "--only-binary=:all:", "--progress-bar", "off",
                "--index-url", variant["torch_index"], "-d", str(trio_dir), *pins)
            for name, item in trio.items():
                filename = _filename(item["download_info"]["url"])
                path = trio_dir / filename
                if _file_sha256(path) != _sha256_of(item):
                    raise Refused(f"{filename} downloaded is not the file the index named")
                trio_urls[name] = item
                extra.append(str(path))
        joint = pip.report("joint", *(a for f in core_files + ml_files for a in ("-r", str(f))), *extra)
        for name, item in trio_urls.items():
            joint[name] = item
    moved = {n: (core[n]["metadata"]["version"], joint[n]["metadata"]["version"])
             for n in core if n in joint and core[n]["metadata"]["version"] != joint[n]["metadata"]["version"]}
    if moved:
        raise Refused("the model stack moves core packages; raise their floor in the core's file:\n"
                      + "\n".join(f"  {n}: {a} alone, {b} with the stack" for n, (a, b) in sorted(moved.items())))

    wheels = work / "wheels"
    wheels.mkdir(exist_ok=True)
    packages = []
    for partition, items in (("core", core), ("ml", {n: i for n, i in joint.items() if n not in core})):
        for name, item in sorted(items.items()):
            url = item["download_info"]["url"]
            filename = _filename(url)
            path = (work / "trio" if name in trio_urls else wheels) / filename
            if not path.exists():
                pip("download", "--no-deps", "--only-binary=:all:", "--progress-bar", "off",
                    *pip.target, "-d", str(wheels), url)
            sha256 = _file_sha256(path)
            expected = _sha256_of(item)
            if expected and expected != sha256:
                raise Refused(f"{filename}: the download is not the file the index named "
                              f"(sha256 {sha256}, expected {expected})")
            unpacked, top_level, pth = _top_level(path)
            packages.append({"name": item["metadata"]["name"], "version": item["metadata"]["version"],
                             "partition": "core" if pth else partition, "filename": filename,
                             "url": url.split("#", 1)[0], "sha256": sha256, "size": path.stat().st_size,
                             "unpacked": unpacked, "top_level": top_level, "pth": pth})
    by_partition = {"core": set(), "ml": set()}
    for p in packages:
        for n in p["top_level"]:
            by_partition[p["partition"]].add(n)
    shared = by_partition["core"] & by_partition["ml"]
    if shared:
        raise Refused(f"a top-level name in both partitions: {', '.join(sorted(shared))}")
    packages.sort(key=lambda p: (p["partition"], _canon(p["name"])))
    return {
        "variant": variant_name,
        "made_with": {"python": platform.python_version(), "pip": pip.version()},
        "min_macos": MIN_MACOS if variant["os"] == "darwin" else None,
        "requirements": {f: requirements_digest(repo / f) for f in variant["core"] + variant["ml"]},
        "packages": packages,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("variant", choices=sorted(VARIANTS))
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--out", type=Path, help="the folder to write <variant>.json to "
                        "(default: the checkout's backend/locks)")
    parser.add_argument("--work", type=Path, help="where the wheels are downloaded (default: a "
                        "temporary folder, removed at the end)")
    args = parser.parse_args(argv)
    work = args.work or Path(tempfile.mkdtemp(prefix="sautium-lock-"))
    work.mkdir(parents=True, exist_ok=True)
    try:
        lock = make(args.variant, args.repo.resolve(), work)
    finally:
        if args.work is None:
            shutil.rmtree(work)
    out = args.out or args.repo / "backend" / "locks"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.variant}.json").write_text(json.dumps(lock, indent=1) + "\n", encoding="utf-8",
                                              newline="\n")
    counts = {part: sum(p["partition"] == part for p in lock["packages"]) for part in ("core", "ml")}
    print(f"{args.variant}: {counts['core']} core + {counts['ml']} model-stack packages -> "
          f"{out / (args.variant + '.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
