#!/usr/bin/env python3
"""What a published node image is made of, and the sources its licences ask
for (docs/RELEASING.md, "The node's images"; scripts/release.py images build
runs each step with `docker buildx`, where the step belongs).

    image_sources.py inventory <out>               in the published image itself, once per architecture
    image_sources.py ubuntu <wanted> <apt> <dest>  in the image's own Ubuntu base
    image_sources.py pypi <wanted> <dest>          beside it

`inventory` lists every package the image holds with its version — Ubuntu's
(by dpkg: the package, its version, its source package and that version, the
architecture), Python's (name, version, the licence its metadata declares),
the npm packages (the agent CLIs, Node.js's own npm), Node.js, Deno and
CPython — and marks those under the GPL or the LGPL. An Ubuntu package is
marked when its copyright file names either, or when it has none: a package
listed for its sources that needs none costs some bytes, one left out is a
duty not met. It also copies the image's own apt lists beyond Ubuntu's (the
PostgreSQL project's, with the key they are signed by), so the sources are
asked of the archive the binaries came from.

`ubuntu` downloads each marked source package at its exact version with
`apt-get source --download-only` (apt checks every file against the signed
index), and a version the archive no longer holds from Launchpad's
librarian, checked against its .dsc. `pypi` downloads the sdist of each
marked Python package at its exact version from PyPI, by the digest PyPI
states. Whatever cannot be fetched stops the step: a published image's
sources are complete or the image is not published.

Standard library only: `inventory` runs under the image's interpreter, the
others under the base's python3.
"""

import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Optional

# The GPL's family as copyright files and package metadata spell it: SPDX-ish
# identifiers (GPL-2+, LGPL-2.1, AGPL-3.0-or-later) and the licences' own names
_GPL = re.compile(r"\b(?:A|L)?GPL\b|\b(?:A|L)?GPL-?[0-9v]|GNU (?:Affero |Lesser |Library )?General Public",
                  re.IGNORECASE)
_LICENCE_FILE = re.compile(r"(?:^|/)(?:LICEN[CS]E|COPYING)[^/]*$", re.IGNORECASE)
HTTP_TIMEOUT_S = 120
LAUNCHPAD = "https://api.launchpad.net/1.0/ubuntu/+archive/primary"
PYPI = "https://pypi.org/pypi"


def gpl(text: str) -> bool:
    """Whether a licence statement names the GPL or the LGPL."""
    return bool(_GPL.search(text or ""))


# -- inventory -------------------------------------------------------------------

def ubuntu_packages(dpkg_lines: Iterable[str], doc_root: Path) -> List[dict]:
    """The installed packages, from dpkg-query's lines (`inventory`'s
    format), each marked by its copyright file."""
    found = []
    for line in dpkg_lines:
        if not line.strip():
            continue
        status, package, binary, version, source, source_version, arch = line.split("\t")
        if not status.startswith("ii"):
            continue
        copyright_file = doc_root / package / "copyright"
        try:
            marked = gpl(copyright_file.read_text(encoding="utf-8", errors="replace"))
            why = "its copyright file" if marked else ""
        except OSError:
            marked, why = True, "no copyright file"
        found.append({"package": binary, "version": version, "source": source or package,
                      "source_version": source_version or version, "architecture": arch,
                      "gpl": marked, **({"why": why} if marked else {})})
    return sorted(found, key=lambda p: p["package"])


def python_packages(site: Path) -> List[dict]:
    """The distributions installed in `site`: the licence each declares
    (License-Expression, License, its License :: classifiers), its own
    licence files read where it declares none, and the shared libraries
    its wheel carries beside it (auditwheel's `<name>.libs/`)."""
    found = []
    for dist in importlib.metadata.distributions(path=[str(site)]):
        meta = dist.metadata
        expression = (meta.get("License-Expression") or "").strip()
        stated = (meta.get("License") or "").strip()
        classifiers = [c for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
        files = [str(f) for f in dist.files or []]
        if expression or stated or classifiers:
            marked = gpl("\n".join([expression, stated[:2000], *classifiers]))
        else:
            texts = [(site / f).read_text(encoding="utf-8", errors="replace") for f in files
                     if ".dist-info/" in f and _LICENCE_FILE.search(f) and (site / f).is_file()]
            marked = not texts or gpl("\n".join(texts))
        licence = expression or "; ".join(filter(None, [stated.splitlines()[0][:200] if stated else "",
                                                        *[c.split(" :: ")[-1] for c in classifiers]]))
        entry = {"name": meta["Name"], "version": dist.version, "licence": licence, "gpl": marked}
        bundled = sorted(f.split("/")[-1] for f in files if re.match(r"[^/]+\.libs/[^/]+$", f))
        if bundled:
            entry["bundled"] = bundled
        found.append(entry)
    return sorted(found, key=lambda p: p["name"].lower())


def npm_packages(roots: Iterable[Path]) -> List[dict]:
    """Every package under each `node_modules` root, nested ones included."""
    found = {}
    for root in roots:
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d != ".bin"]
            parent = Path(folder).parent
            if "package.json" not in files or not (parent.name == "node_modules"
                                                   or parent.name.startswith("@")
                                                   and parent.parent.name == "node_modules"):
                continue
            meta = json.loads((Path(folder) / "package.json").read_text(encoding="utf-8"))
            licence = meta.get("license") or ""
            licence = licence.get("type", "") if isinstance(licence, dict) else str(licence)
            found[(meta.get("name"), meta.get("version"))] = {
                "name": meta.get("name"), "version": meta.get("version"), "licence": licence,
                "gpl": gpl(licence), "where": str(root)}
    return sorted(found.values(), key=lambda p: (p["name"] or "", p["version"] or ""))


def _version(*command: str) -> Optional[str]:
    if shutil.which(command[0]) is None:
        return None
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip().splitlines()[0]


def apt_lists(out: Path) -> None:
    """The image's apt lists beyond Ubuntu's own, and the keys they are
    signed by, into `out`."""
    out.mkdir(parents=True, exist_ok=True)
    for listed in sorted(Path("/etc/apt/sources.list.d").glob("*.list")):
        text = listed.read_text(encoding="utf-8")
        (out / "sources.list.d").mkdir(parents=True, exist_ok=True)
        (out / "sources.list.d" / listed.name).write_text(text, encoding="utf-8")
        for key in re.findall(r"signed-by=([^\s\]]+)", text):
            target = out / "keyrings" / Path(key).name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(key, target)


def inventory(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    listed = subprocess.run(
        ["dpkg-query", "-W", "-f", "${db:Status-Abbrev}\t${Package}\t${binary:Package}\t${Version}\t"
                                   "${source:Package}\t${source:Version}\t${Architecture}\n"],
        check=True, capture_output=True, text=True).stdout.splitlines()
    site = Path(next(p for p in sys.path if p.endswith("site-packages") and Path(p).is_dir()))
    roots = [p for p in [*sorted(Path("/opt/agents").glob("*/node_modules")),
                         Path("/usr/local/lib/node_modules")] if p.is_dir()]
    found = {
        "architecture": subprocess.run(["dpkg", "--print-architecture"], check=True, capture_output=True,
                                       text=True).stdout.strip(),
        "runtimes": {"cpython": platform.python_version(), "node": _version("node", "--version"),
                     "deno": _version("deno", "--version"),
                     "claude-code": os.environ.get("SAUTIUM_CLAUDE_CODE")},
        "ubuntu": ubuntu_packages(listed, Path("/usr/share/doc")),
        "python": python_packages(site),
        "npm": npm_packages(roots),
    }
    (out / "packages.json").write_text(json.dumps(found, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    apt_lists(out / "apt")


# -- the sources -------------------------------------------------------------------

def _get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}),
                                timeout=HTTP_TIMEOUT_S) as response:
        return response.read()


def _download(url: str, target: Path, sha256: Optional[str] = None) -> str:
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as response, open(target, "wb") as out:
        for chunk in iter(lambda: response.read(1 << 20), b""):
            digest.update(chunk)
            out.write(chunk)
    if sha256 is not None and digest.hexdigest() != sha256:
        target.unlink()
        raise SystemExit(f"{url}: other bytes than its digest names")
    return digest.hexdigest()


def _dsc_checksums(dsc: Path) -> Dict[str, str]:
    """The files a .dsc names, with their SHA-256."""
    text = dsc.read_text(encoding="utf-8", errors="replace")
    block = re.search(r"^Checksums-Sha256:\n((?: .+\n)+)", text, re.MULTILINE)
    if block is None:
        raise SystemExit(f"{dsc.name} names no SHA-256 of its files")
    return {name: sha for sha, _, name in (line.split() for line in block.group(1).splitlines())}


def from_launchpad(source: str, version: str, folder: Path) -> None:
    """A source package the archive no longer serves, from Launchpad's
    librarian: the files its publishing record names, each checked against
    the .dsc among them."""
    query = urllib.parse.urlencode({"ws.op": "getPublishedSources", "source_name": source, "version": version,
                                    "exact_match": "true"})
    entries = json.loads(_get(f"{LAUNCHPAD}?{query}")).get("entries") or []
    if not entries:
        raise SystemExit(f"{source} {version}: neither the archive nor Launchpad has it")
    urls = json.loads(_get(entries[0]["self_link"] + "?ws.op=sourceFileUrls"))
    for url in urls:
        _download(url, folder / urllib.parse.unquote(url.rsplit("/", 1)[1]))
    dsc = next(folder.glob("*.dsc"), None)
    if dsc is None:
        raise SystemExit(f"{source} {version}: Launchpad lists no .dsc")
    for name, sha in _dsc_checksums(dsc).items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != sha:
            raise SystemExit(f"{source} {version}: {name} is not the file its .dsc names")


def enable_sources(apt: Path) -> None:
    """Ubuntu's source lines, and the image's own other lists as source
    lines, signed by the keys the image holds."""
    main = Path("/etc/apt/sources.list")
    main.write_text(re.sub(r"^# deb-src ", "deb-src ", main.read_text(encoding="utf-8"), flags=re.MULTILINE),
                    encoding="utf-8")
    for key in sorted((apt / "keyrings").glob("*")) if (apt / "keyrings").is_dir() else []:
        shutil.copyfile(key, Path("/usr/share/keyrings") / key.name)
    for listed in sorted((apt / "sources.list.d").glob("*.list")) if (apt / "sources.list.d").is_dir() else []:
        text = re.sub(r"^deb ", "deb-src ", listed.read_text(encoding="utf-8"), flags=re.MULTILINE)
        Path("/etc/apt/sources.list.d", listed.name).write_text(text, encoding="utf-8")


def ubuntu_sources(wanted: List[dict], apt: Path, dest: Path) -> None:
    enable_sources(apt)
    subprocess.run(["apt-get", "update", "-qq"], check=True)
    fetched = []
    for item in sorted(wanted, key=lambda w: (w["source"], w["source_version"])):
        source, version = item["source"], item["source_version"]
        folder = dest / f"{source}_{version.split(':', 1)[-1]}"
        folder.mkdir(parents=True)
        got = subprocess.run(["apt-get", "source", "--download-only", "-qq", "-o", "APT::Sandbox::User=root",
                              f"{source}={version}"], cwd=folder, capture_output=True, text=True)
        origin = "archive"
        if got.returncode != 0:
            print(f"{source} {version}: not in the archive ({got.stderr.strip()[-200:]}); asking Launchpad",
                  flush=True)
            for leftover in folder.iterdir():
                leftover.unlink()
            from_launchpad(source, version, folder)
            origin = "launchpad"
        fetched.append({"source": source, "version": version, "from": origin,
                        "files": sorted(p.name for p in folder.iterdir())})
    (dest / "fetched.json").write_text(json.dumps(fetched, indent=1) + "\n", encoding="utf-8")


def pypi_sources(wanted: List[dict], dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    fetched = []
    for item in sorted(wanted, key=lambda w: w["name"].lower()):
        name, version = item["name"], item["version"]
        release = json.loads(_get(f"{PYPI}/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json"))
        sdists = [u for u in release.get("urls") or [] if u.get("packagetype") == "sdist"]
        if not sdists:
            raise SystemExit(f"{name} {version}: PyPI has no source distribution of it")
        for sdist in sdists:
            _download(sdist["url"], dest / sdist["filename"], sdist["digests"]["sha256"])
        fetched.append({"name": name, "version": version, "files": [s["filename"] for s in sdists]})
    (dest / "fetched.json").write_text(json.dumps(fetched, indent=1) + "\n", encoding="utf-8")


def main() -> None:
    step, *args = sys.argv[1:]
    if step == "inventory":
        inventory(Path(args[0]))
    elif step == "ubuntu":
        ubuntu_sources(json.loads(Path(args[0]).read_text(encoding="utf-8")), Path(args[1]), Path(args[2]))
    elif step == "pypi":
        pypi_sources(json.loads(Path(args[0]).read_text(encoding="utf-8")), Path(args[1]))
    else:
        raise SystemExit(f"no step {step!r}")


if __name__ == "__main__":
    main()
