#!/usr/bin/env python3
"""What a published node image is made of, and the sources its licences ask
for (docs/RELEASING.md, "The node's images"; scripts/release.py images build
runs each step with `docker buildx`, where the step belongs).

    image_sources.py inventory <table> <out>          in the published image itself, once per architecture
    image_sources.py ubuntu <wanted> <apt> <dest> <cache>     in the image's own Ubuntu base
    image_sources.py pypi <wanted> <dest> <cache>             beside it
    image_sources.py bundled <wanted> <dest> <list> <cache>   beside it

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

A Python package is marked by its own declared licence, which says nothing
of the libraries its wheel carries: GCC's runtime grafted into numpy and
scipy, libsndfile shipped as soundfile's data, the C library's loader in
torchvision's. So `inventory` also reads every ELF file a distribution's
RECORD names that is not one of its extension modules (those define
`PyInit_<name>`, the symbol the import system calls), and identifies each by
its name — its soname, the repair tool's hash taken out — through the table
beside this script (bundled_libraries.json): the project, the licence, and
whether it is copyleft. A copyleft library's version is what the library
itself carries, read the ways its row names: the package build its debug
link names (`<file>-<version>-<release>.<arch>.debug`), a GNU build id or
the file's own digest the row pins to a build, the GCC release its
`.comment` names (a GCC runtime library is compiled by the GCC it belongs
to), or a version string; the row names that version's source by URL and
SHA-256. A permissive library is listed with its licence text: the wheel's
own licence file that holds it, else the text the row pins. A library
others are linked into statically (soundfile's libsndfile: mpg123, LAME and
the Xiph codecs) says nothing of them itself, so its row names them by the
build — the file's own digest: each one's version, a copyleft one's source,
a permissive one's licence text. What the table does not know is listed as
unknown, and images build stops on it by name.

The image's own stages build some of what it runs from source (ffmpeg and
ffprobe, fpcalc: backend/Dockerfile.mac), and each writes down what it built
— every part's name, version and licence, whether it is copyleft, and the
source tarball by the URL and SHA-256 the stage checked — as a JSON list in
/usr/local/share/doc/sautium/built/; `inventory` lists those parts as they
are written (`built`).

An npm package's declared licence says as little of the native files it
carries: the Codex CLI's platform package holds its own programs beside
bubblewrap (LGPL) and ripgrep. So every ELF file under a package's folder
(a nested package's are its own) is identified through the same table, its
rows named `of` the package; an npm package has no extension modules, so
every one of them needs a row. A package's own `licenses/` folder and
NOTICE are licence files its rows' texts are searched in.

`bundled` downloads the copyleft libraries' sources, the copyleft built
parts' and the pinned licence texts, each checked against its digest.

Every file fetched by a digest known before it is asked for — `bundled`'s,
`pypi`'s, a superseded version's from Launchpad — is kept in `<cache>` under
its SHA-256 once its bytes are checked, with the URL it came from, and taken
from there (checked again) by a later run: a BuildKit cache mount, so a run a failing server stopped
resumes where it stopped. A server that fails as an unwell one does is asked
again on a schedule bounded in total (_patiently).

`ubuntu` downloads each marked source package at its exact version with
`apt-get source --download-only` (apt checks every file against the signed
index), and a version the archive no longer holds by Launchpad's
publishing record: the files it names, each checked against the SHA-256 it
states and against the .dsc among them, from Launchpad's librarian — or,
when the librarian times out, drops the connection or answers 5xx, from
Ubuntu's snapshot of the archive at the last moment it published the
version. `pypi` downloads the sdist of each
marked Python package at its exact version from PyPI, by the digest PyPI
states. Whatever cannot be fetched stops the step: a published image's
sources are complete or the image is not published.

Standard library only: `inventory` runs under the image's interpreter, the
others under the base's python3.
"""

import hashlib
import http.client
import importlib.metadata
import io
import json
import os
import platform
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Dict, Iterable, List, Optional, Tuple, TypeVar

# The GPL's family as copyright files and package metadata spell it: SPDX-ish
# identifiers (GPL-2+, LGPL-2.1, AGPL-3.0-or-later) and the licences' own names
_GPL = re.compile(r"\b(?:A|L)?GPL\b|\b(?:A|L)?GPL-?[0-9v]|GNU (?:Affero |Lesser |Library )?General Public",
                  re.IGNORECASE)
_LICENCE_FILE = re.compile(r"(?:^|/)(?:LICEN[CS]E|COPYING)[^/]*$", re.IGNORECASE)
# What an npm package keeps its parts' notices in besides: a NOTICE, and a
# licenses/ folder of texts named for each part (Codex's voice runtime)
_NPM_LICENCE_FILE = re.compile(r"(?:^|/)(?:(?:LICEN[CS]E|COPYING|NOTICE)[^/]*|licen[cs]es/[^/]+)$", re.IGNORECASE)
# Per connect and per read: what a stalled server costs before the next
# attempt (_patiently)
HTTP_TIMEOUT_S = 30
LAUNCHPAD = "https://api.launchpad.net/1.0/ubuntu/+archive/primary"
SNAPSHOT = "https://snapshot.ubuntu.com/ubuntu"
PYPI = "https://pypi.org/pypi"


def gpl(text: str) -> bool:
    """Whether a licence statement names the GPL or the LGPL."""
    return bool(_GPL.search(text or ""))


# -- ELF: what a file a wheel carries says of itself -------------------------------

_PT_INTERP, _DT_SONAME, _SHT_NOBITS = 3, 14, 8
# What a repair tool adds to a library's name to keep it apart from the
# system's: auditwheel's `-<8 hex>` (twice, for a library grafted into a wheel
# whose own libraries were grafted before), PyTorch's `.<8 hex>`
_REPAIR_HASH = re.compile(r"(?:[-.][0-9a-f]{8})+(?=\.so(?:\.|$))")
# A distribution's build names its package in the debug link:
# `<file>-<version>-<release>.<arch>.debug` (RHEL 8's and AlmaLinux's)
_DEBUGLINK_BUILD = re.compile(r"^.+?\.so(?:\.[0-9A-Za-z]+)*-(?P<version>[0-9][^-]*-[^-]+)\.(?:x86_64|aarch64)\.debug$")


def elf_facts(path: Path) -> Optional[dict]:
    """What an ELF file says of itself, read from its headers: its soname,
    whether it is a program (it names an interpreter), whether it defines
    `PyInit_<its module name>` — the one symbol the import system calls, so
    a file that does is an extension module —, the GCC releases its
    `.comment` names, its `.gnu_debuglink` (a distribution's build names its
    package there) and its GNU build id. None for a file that is not ELF."""
    with open(path, "rb") as f:
        ident = f.read(16)
        if len(ident) < 16 or ident[:4] != b"\x7fELF" or ident[4] not in (1, 2) or ident[5] not in (1, 2):
            return None
        wide, order = ident[4] == 2, "<" if ident[5] == 1 else ">"
        header = struct.unpack(order + ("HHIQQQIHHHHHH" if wide else "HHIIIIIHHHHHH"), f.read(48 if wide else 36))
        phoff, shoff, phentsize, phnum, shentsize, shnum, shstrndx = header[4], header[5], *header[8:]
        f.seek(phoff)
        interp = any(struct.unpack_from(order + "I", f.read(phentsize))[0] == _PT_INTERP for _ in range(phnum))
        f.seek(shoff)
        layout = order + ("IIQQQQIIQQ" if wide else "IIIIIIIIII")
        sections = [struct.unpack(layout, f.read(shentsize)) for _ in range(shnum if shoff else 0)]

        def body(index: int) -> bytes:
            kind, offset, size = sections[index][1], sections[index][4], sections[index][5]
            if kind == _SHT_NOBITS:
                return b""
            f.seek(offset)
            return f.read(size)

        def text(table: bytes, at: int) -> str:
            return table[at:table.index(b"\0", at)].decode("latin-1")

        names = body(shstrndx) if sections else b""
        by_name = {text(names, s[0]): i for i, s in enumerate(sections)}
        soname, extension = None, False
        if ".dynamic" in by_name:
            strings = body(sections[by_name[".dynamic"]][6])
            entry = order + ("qQ" if wide else "iI")
            dynamic = body(by_name[".dynamic"])
            for at in range(0, len(dynamic), struct.calcsize(entry)):
                tag, value = struct.unpack_from(entry, dynamic, at)
                if tag == _DT_SONAME:
                    soname = text(strings, value)
            module = path.name.split(".", 1)[0]
            init = "PyInit_" + (path.parent.name if module == "__init__" else module)
            if ".dynsym" in by_name and b"\0" + init.encode() + b"\0" in b"\0" + strings:
                symbol = order + ("IBBHQQ" if wide else "IIIBBH")
                table = body(by_name[".dynsym"])
                for at in range(0, len(table), struct.calcsize(symbol)):
                    fields = struct.unpack_from(symbol, table, at)
                    if (fields[3] if wide else fields[5]) != 0 and text(strings, fields[0]) == init:
                        extension = True
                        break
        comment = body(by_name[".comment"]).decode("latin-1") if ".comment" in by_name else ""
        debuglink = text(body(by_name[".gnu_debuglink"]), 0) if ".gnu_debuglink" in by_name else None
        build_id = None
        if ".note.gnu.build-id" in by_name:
            note = body(by_name[".note.gnu.build-id"])
            name_size, desc_size, _ = struct.unpack_from(order + "III", note)
            start = 12 + (name_size + 3) // 4 * 4
            build_id = note[start:start + desc_size].hex()
    return {"soname": soname, "program": interp, "extension": extension,
            "gcc": sorted(set(re.findall(r"GCC: \([^)]*\) ([0-9]+\.[0-9]+\.[0-9]+)", comment))),
            "debuglink": debuglink, "build_id": build_id}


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


def load_table(path: Path) -> List[dict]:
    """The rows of the bundled libraries' table (bundled_libraries.json)."""
    table = json.loads(path.read_text(encoding="utf-8"))
    if table.get("format") != 1:
        raise SystemExit(f"{path.name}: a format this script does not read ({table.get('format')!r})")
    return table["libraries"]


def _dist_key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def library_version(row: dict, path: Path, facts: dict) -> Optional[str]:
    """The version of the library `row` identified, by the first of the
    row's ways to read it that names one — never a guess: a way that finds
    nothing, or more than one, gives way to the next, and after the last
    the version is unknown."""
    for way in row.get("version", []):
        if way == "debuglink":
            built = _DEBUGLINK_BUILD.match(facts["debuglink"] or "")
            if built:
                return built.group("version")
        elif way == "build_id":
            if facts["build_id"] in row.get("build_ids", {}):
                return row["build_ids"][facts["build_id"]]
        elif way == "digest":
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in row.get("digests", {}):
                return row["digests"][digest]
        elif way == "gcc":
            # A GCC runtime library is compiled by the GCC it is part of; an
            # older release beside it in .comment is the C library's start files
            if facts["gcc"]:
                return max(facts["gcc"], key=lambda v: tuple(int(n) for n in v.split(".")))
        elif way == "string":
            said = set(re.findall(row["string"].encode(), path.read_bytes()))
            if len(said) == 1:
                return said.pop().decode("latin-1")
        else:
            raise SystemExit(f"bundled_libraries.json: {row['project']}: no way {way!r} to read a version")
    return None


def linked_library(part: dict) -> dict:
    """A library linked statically into another, as the list states it:
    what its row says of it, a permissive one's pinned text under the key
    every library's has."""
    stated = {key: part[key] for key in ("project", "licence", "copyleft", "version")}
    return {**stated, "source": part["source"]} if part["copyleft"] else {**stated, "licence_text": part["text"]}


def bundled_libraries(table: List[dict], dist_name: str, site: Path, files: List[str],
                      licence_files: List[str], own_files: List[str]) -> Tuple[List[dict], dict]:
    """Every library a distribution or an npm package carries — each ELF
    file of its RECORD (of its folder) that is not one of its extension
    modules: what a repair tool grafted into `<name>.libs/`, what it ships
    as data (soundfile's libsndfile), its own libraries and programs —
    identified by the table: (the libraries, the texts of the licence files
    they cite). `licence_files`: the files a row's texts are searched in;
    `own_files`: those that are its own licence. A library the table does
    not name, a copyleft one whose version or source it does not know, a
    permissive one whose licence text is found nowhere, one others are
    linked into in a build the table does not know, is listed with
    `unknown`: images build stops on it by name."""
    texts: Dict[str, str] = {}
    found = []
    for relative in files:
        path = site / relative
        if not path.is_file() or path.is_symlink():
            continue
        facts = elf_facts(path)
        if facts is None or facts["extension"]:
            continue
        name = _REPAIR_HASH.sub("", facts["soname"] or path.name)
        entry = {"file": relative, "name": name}
        rows = [r for r in table if re.fullmatch(r["name"], name)
                and ("of" not in r or _dist_key(dist_name) in map(_dist_key, r["of"]))]
        if not rows:
            found.append({**entry, "unknown": "no row of the table names it"})
            continue
        row = rows[0]
        entry.update(project=row["project"], licence=row["licence"], copyleft=row["copyleft"])
        if "static" in row:
            # A library others are linked into names none of them in its
            # headers: they are known of a build, and a build by its bytes
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            linked = next((build["linked"] for build in row["static"] if digest in build["digests"]), None)
            if linked is None:
                found.append({**entry, "unknown": "the libraries linked into it: the table names them for no "
                                                  f"build with this file's digest ({digest})"})
                continue
            entry["static"] = [linked_library(part) for part in linked]
        if row["copyleft"]:
            version = library_version(row, path, facts)
            if version is None:
                entry["unknown"] = "its version: the library names none the table can read"
            elif version not in row.get("sources", {}):
                entry.update(version=version, unknown=f"the source of version {version}: the table has none")
            else:
                entry.update(version=version, source=row["sources"][version])
        else:
            held = own_files if row.get("own") else [
                f for f in licence_files
                if any(re.search(t, (site / f).read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
                       for t in row.get("texts", []))]
            if held:
                entry["licence_file"] = held[0]
                texts[held[0]] = (site / held[0]).read_text(encoding="utf-8", errors="replace")
            elif "text" in row:
                entry["licence_text"] = row["text"]
            else:
                entry["unknown"] = "its licence text: neither the package's licence files nor the table hold it"
        found.append(entry)
    return sorted(found, key=lambda b: b["file"]), texts


def python_packages(site: Path, table: List[dict]) -> List[dict]:
    """The distributions installed in `site`: the licence each declares
    (License-Expression, License, its License :: classifiers), its own
    licence files read where it declares none, and the libraries its wheel
    carries (bundled_libraries)."""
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
        licence_files = sorted(f for f in files if _LICENCE_FILE.search(f) or ".dist-info/licenses/" in f)
        bundled, texts = bundled_libraries(table, meta["Name"], site, files, licence_files,
                                           [f for f in licence_files if ".dist-info/" in f])
        if bundled:
            entry["bundled"] = bundled
        if texts:
            entry["licence_texts"] = texts
        found.append(entry)
    return sorted(found, key=lambda p: p["name"].lower())


def _package_files(folder: Path) -> List[str]:
    """The files of the npm package in `folder`, relative to it: not those
    of the packages nested in its own node_modules."""
    files = []
    for at, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d != "node_modules"]
        files += [str((Path(at) / name).relative_to(folder)) for name in names]
    return sorted(files)


def npm_packages(roots: Iterable[Path], table: List[dict]) -> List[dict]:
    """Every package under each `node_modules` root, nested ones included,
    with the native files each carries (bundled_libraries): its own
    licence files are those at its top, and its NOTICE and licenses/
    folders are searched for its parts' texts. The roots are `npm ci`'s of
    a lockfile from the registry: every folder under them is a package's,
    and none is a link to elsewhere (npm links only for `file:` and
    workspace dependencies, which no pinned lockfile has)."""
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
            entry = {"name": meta.get("name"), "version": meta.get("version"), "licence": licence,
                     "gpl": gpl(licence), "where": str(root)}
            package_files = _package_files(Path(folder))
            licence_files = [f for f in package_files if _NPM_LICENCE_FILE.search(f)]
            bundled, texts = bundled_libraries(table, meta.get("name") or "", Path(folder), package_files,
                                               licence_files, [f for f in licence_files if "/" not in f])
            if bundled:
                entry["bundled"] = bundled
            if texts:
                entry["licence_texts"] = texts
            # by folder: two copies of one name and version each say what they carry
            found[folder] = entry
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


# Where the image's own stages write what they built from source
BUILT = Path("/usr/local/share/doc/sautium/built")


def built_parts(folder: Path) -> List[dict]:
    """The parts the image's stages built from source, as they wrote them
    down (BUILT): each one's name, version, licence, copyleft, what holds it
    (`in`) and its source by URL and SHA-256."""
    return [part for listed in sorted(folder.glob("*.json"))
            for part in json.loads(listed.read_text(encoding="utf-8"))]


def inventory(table: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    listed = subprocess.run(
        ["dpkg-query", "-W", "-f", "${db:Status-Abbrev}\t${Package}\t${binary:Package}\t${Version}\t"
                                   "${source:Package}\t${source:Version}\t${Architecture}\n"],
        check=True, capture_output=True, text=True).stdout.splitlines()
    site = Path(next(p for p in sys.path if p.endswith("site-packages") and Path(p).is_dir()))
    roots = [p for p in [*sorted(Path("/opt/agents").glob("*/node_modules")),
                         Path("/usr/local/lib/node_modules")] if p.is_dir()]
    rows = load_table(table)
    found = {
        "architecture": subprocess.run(["dpkg", "--print-architecture"], check=True, capture_output=True,
                                       text=True).stdout.strip(),
        "runtimes": {"cpython": platform.python_version(), "node": _version("node", "--version"),
                     "deno": _version("deno", "--version"),
                     "claude-code": os.environ.get("SAUTIUM_CLAUDE_CODE")},
        "ubuntu": ubuntu_packages(listed, Path("/usr/share/doc")),
        "python": python_packages(site, rows),
        "npm": npm_packages(roots, rows),
        "built": built_parts(BUILT),
    }
    (out / "packages.json").write_text(json.dumps(found, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    apt_lists(out / "apt")


# -- the sources -------------------------------------------------------------------

# What a request fails with as an unwell service does: a urllib.error for the
# connection (a 5xx answer is an HTTPError, sorted by _transient), a socket's
# timeout or reset or TLS failure mid-body, a body cut short. Not a local
# OSError — a full disk is no reason to ask another server
_FAILED = (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError, http.client.HTTPException)
# Patience with an unwell service, bounded: a round asks each source in turn,
# the next round after its wait, and no attempt starts once PATIENCE_S has
# passed since the first (one under way runs on, each read bounded by
# HTTP_TIMEOUT_S). What a run gave up on, a rerun asks for again — every file
# it fetched and checked is in the cache (_fetch)
ROUND_WAITS_S = (0, 5, 15, 45)
PATIENCE_S = 180
_T = TypeVar("_T")


def _transient(error: BaseException) -> bool:
    """Whether a failed request failed as an unwell service does — a
    timeout, a refused or dropped connection, a 5xx — rather than saying
    the thing asked for is not there (a 4xx)."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500
    return isinstance(error, _FAILED)


def _said(error: BaseException) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code} {error.reason}"
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return str(error) or type(error).__name__


def _patiently(what: str, asked: List[Tuple[str, str]], attempt: Callable[[str], _T]) -> Tuple[_T, str]:
    """`attempt` of each source's URL (`asked`: its name, its URL; the first
    the authority, the others fallbacks) in turn, round after round on
    ROUND_WAITS_S while each fails as an unwell service does: what the first
    to succeed gives, and its URL. Every failed attempt is a line of the log.
    A fallback that answers 4xx lacks the thing and is asked no more; the
    authority's 4xx stops it at once, as does running out of patience, by a
    SystemExit naming each source asked and how it last failed."""
    started = time.monotonic()
    failed: Dict[str, Tuple[str, BaseException]] = {}
    dropped = set()
    plan = [(wait if at == 0 else 0, name, url) for wait in ROUND_WAITS_S for at, (name, url) in enumerate(asked)]
    attempts = 0
    for index, (wait, name, url) in enumerate(plan):
        if name in dropped:
            continue
        if time.monotonic() - started + wait > PATIENCE_S:
            break
        if wait:
            time.sleep(wait)
        attempts += 1
        try:
            got = attempt(url)
        except _FAILED as e:
            failed[name], last = (url, e), name
            if not _transient(e):
                if name == asked[0][0]:
                    break
                dropped.add(name)
            following = next((step for step in plan[index + 1:] if step[1] not in dropped), None)
            if following is None or time.monotonic() - started + following[0] > PATIENCE_S:
                then = "; giving up"
            else:
                then = f"; {following[1]} next" + (f", in {following[0]} s" if following[0] else "")
            print(f"{what}: {name} " + ("failed" if _transient(e) else "answered") + f" ({_said(e)})"
                  + ("" if _transient(e) else ", asked no more") + f", attempt {attempts} of at most {len(plan)}"
                  + then, flush=True)
            continue
        if failed:
            print(f"{what}: {name} served it, attempt {attempts}", flush=True)
        return got, url
    spent = f"{attempts} attempts over {time.monotonic() - started:.0f} s"
    each = [f"{name} ({url}: {_said(e)})" for name, (url, e) in failed.items()]
    refused = None if _transient(failed[last][1]) else f"{last} answered {_said(failed[last][1])}"
    if len(each) > 1:
        raise SystemExit(f"{what}: neither {' nor '.join(each)} served it, {spent}"
                         + (f" (stopped at once: {refused})" if refused and last == asked[0][0] else ""))
    if refused:
        raise SystemExit(f"{what}: {refused}")
    raise SystemExit(f"{what}: {each[0]} did not serve it, {spent}")


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc


def _get(url: str) -> bytes:
    def request(asked: str) -> bytes:
        with urllib.request.urlopen(urllib.request.Request(asked, headers={"Accept": "application/json"}),
                                    timeout=HTTP_TIMEOUT_S) as response:
            return response.read()
    return _patiently(url, [(_host(url), url)], request)[0]


def _download(url: str, target: Path, sha256: str) -> None:
    """`url`'s bytes into `target` if they are those `sha256` names; a
    failed or other answer leaves no file."""
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as response, open(target, "wb") as out:
            for chunk in iter(lambda: response.read(1 << 20), b""):
                digest.update(chunk)
                out.write(chunk)
            # A body the server closed short of its Content-Length reads as
            # a plain end (http.client raises nothing): a failed request, not
            # other bytes
            if response.length:
                raise http.client.IncompleteRead(b"", response.length)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    if digest.hexdigest() != sha256:
        target.unlink()
        raise SystemExit(f"{url}: other bytes than its digest names")


def _from_cache(what: str, entry: Path, target: Path, sha256: str) -> Optional[str]:
    """`target` from the cache's entry of its digest, if the entry holds
    those bytes: the URL they first came from (its `.url` beside it). An
    entry that holds others is taken out, and no file left."""
    try:
        came_from = entry.with_name(entry.name + ".url").read_text(encoding="utf-8")
        held = open(entry, "rb")
    except FileNotFoundError:
        return None
    digest = hashlib.sha256()
    with held, open(target, "wb") as out:
        for chunk in iter(lambda: held.read(1 << 20), b""):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() == sha256:
        return came_from
    print(f"{what}: the cache holds other bytes than its digest names; fetching it again", flush=True)
    target.unlink()
    entry.unlink(missing_ok=True)
    return None


def _keep(source: BinaryIO, entry: Path) -> None:
    """`source`'s bytes as `entry`: written beside it and renamed, so an
    entry is never a part of them."""
    handle, partial = tempfile.mkstemp(dir=entry.parent, prefix=f".{entry.name}.")
    try:
        with os.fdopen(handle, "wb") as out:
            shutil.copyfileobj(source, out, 1 << 20)
        os.replace(partial, entry)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise


def _fetch(what: str, asked: List[Tuple[str, str]], target: Path, sha256: str, cache: Path) -> Tuple[str, bool]:
    """One file, held to its SHA-256: from the cache, which outlives a failed
    run (a BuildKit cache mount, by digest), else from the first source of
    `asked` to serve it (_patiently) and then kept in the cache with the URL
    it came from — the URL first, then the bytes checked whole, each written
    beside its entry and renamed. What `target` holds is the same bytes
    either way. (The URL it came from, first; whether the cache gave it.)"""
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise SystemExit(f"{what}: {sha256!r} is no SHA-256")
    entry = cache / "sha256" / sha256
    came_from = _from_cache(what, entry, target, sha256)
    if came_from is not None:
        return came_from, True
    _, url = _patiently(what, asked, lambda asked_url: _download(asked_url, target, sha256))
    entry.parent.mkdir(parents=True, exist_ok=True)
    _keep(io.BytesIO(url.encode("utf-8")), entry.with_name(entry.name + ".url"))
    with open(target, "rb") as fetched:
        _keep(fetched, entry)
    return url, False


def _dsc_checksums(dsc: Path) -> Dict[str, str]:
    """The files a .dsc names, with their SHA-256."""
    text = dsc.read_text(encoding="utf-8", errors="replace")
    block = re.search(r"^Checksums-Sha256:\n((?: .+\n)+)", text, re.MULTILINE)
    if block is None:
        raise SystemExit(f"{dsc.name} names no SHA-256 of its files")
    return {name: sha for sha, _, name in (line.split() for line in block.group(1).splitlines())}


def pool_path(source: str, component: str) -> str:
    """Where the archive keeps a source package's files: under its
    component, the first letter of its name (the first four for a lib*
    one), its name."""
    return f"pool/{component}/{source[:4] if source.startswith('lib') else source[0]}/{source}"


def published_until(entry: dict) -> datetime:
    """The last moment the archive published a Launchpad publishing record:
    when it was superseded or deleted, else now. Its files are in the pool
    then, and in the pool until it is removed, at least a day later."""
    pending = entry.get("date_made_pending")
    return datetime.fromisoformat(pending) if pending else datetime.now(timezone.utc)


def from_launchpad(source: str, version: str, folder: Path, cache: Path) -> Tuple[Dict[str, str], List[str]]:
    """A source package the archive no longer serves: the files Launchpad's
    publishing record names, each checked against the SHA-256 the record
    states, then against the .dsc among them; from the cache, Launchpad's
    librarian, or Ubuntu's snapshot of the archive at the last moment the
    record was published, the two asked in turn (_fetch). (The URL each
    file came from, a cached one's first; the files the cache gave.)"""
    query = urllib.parse.urlencode({"ws.op": "getPublishedSources", "source_name": source, "version": version,
                                    "exact_match": "true"})
    entries = [e for e in json.loads(_get(f"{LAUNCHPAD}?{query}")).get("entries") or [] if e.get("date_published")]
    if not entries:
        raise SystemExit(f"{source} {version}: neither the archive nor Launchpad has it")
    record = max(entries, key=published_until)
    snapshot = (f"{SNAPSHOT}/{published_until(record).astimezone(timezone.utc):%Y%m%dT%H%M%SZ}/"
                f"{pool_path(source, record['component_name'])}")
    came_from, cached = {}, []
    for listed in json.loads(_get(record["self_link"] + "?ws.op=sourceFileUrls&include_meta=true")):
        name = urllib.parse.unquote(listed["url"].rsplit("/", 1)[1])
        came_from[name], held = _fetch(f"{source} {version}: {name}",
                                       [("Launchpad's librarian", listed["url"]),
                                        ("Ubuntu's snapshot", f"{snapshot}/{urllib.parse.quote(name)}")],
                                       folder / name, listed["sha256"], cache)
        if held:
            cached.append(name)
    dsc = next(folder.glob("*.dsc"), None)
    if dsc is None:
        raise SystemExit(f"{source} {version}: Launchpad lists no .dsc")
    for name, sha in _dsc_checksums(dsc).items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != sha:
            raise SystemExit(f"{source} {version}: {name} is not the file its .dsc names")
    return came_from, sorted(cached)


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


def ubuntu_sources(wanted: List[dict], apt: Path, dest: Path, cache: Path) -> None:
    enable_sources(apt)
    subprocess.run(["apt-get", "update", "-qq"], check=True)
    fetched = []
    for item in sorted(wanted, key=lambda w: (w["source"], w["source_version"])):
        source, version = item["source"], item["source_version"]
        folder = dest / f"{source}_{version.split(':', 1)[-1]}"
        folder.mkdir(parents=True)
        got = subprocess.run(["apt-get", "source", "--download-only", "-qq", "-o", "APT::Sandbox::User=root",
                              f"{source}={version}"], cwd=folder, capture_output=True, text=True)
        origin: dict = {"from": "archive"}
        if got.returncode != 0:
            print(f"{source} {version}: not in the archive ({got.stderr.strip()[-200:]}); asking Launchpad",
                  flush=True)
            for leftover in folder.iterdir():
                leftover.unlink()
            urls, cached = from_launchpad(source, version, folder, cache)
            # a file a rerun took from the cache is named by the URL it first came from, and listed as cached
            origin = {"from": "launchpad", "urls": urls, **({"cached": cached} if cached else {})}
        fetched.append({"source": source, "version": version, **origin,
                        "files": sorted(p.name for p in folder.iterdir())})
    (dest / "fetched.json").write_text(json.dumps(fetched, indent=1) + "\n", encoding="utf-8")


def pypi_sources(wanted: List[dict], dest: Path, cache: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    fetched = []
    for item in sorted(wanted, key=lambda w: w["name"].lower()):
        name, version = item["name"], item["version"]
        release = json.loads(_get(f"{PYPI}/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json"))
        sdists = [u for u in release.get("urls") or [] if u.get("packagetype") == "sdist"]
        if not sdists:
            raise SystemExit(f"{name} {version}: PyPI has no source distribution of it")
        for sdist in sdists:
            _fetch(f"{name} {version}: {sdist['filename']}", [(_host(sdist["url"]), sdist["url"])],
                   dest / sdist["filename"], sdist["digests"]["sha256"], cache)
        fetched.append({"name": name, "version": version, "files": [s["filename"] for s in sdists]})
    (dest / "fetched.json").write_text(json.dumps(fetched, indent=1) + "\n", encoding="utf-8")


def bundled_sources(wanted: List[dict], dest: Path, listing: Path, cache: Path) -> None:
    """The sources of the copyleft libraries the wheels carry and of the
    copyleft parts the image's stages built, and the licence texts of
    permissive libraries the wheels do not carry, each fetched once and
    checked against the digest the table pins, or the stage checked; the
    list of what was fetched into `listing`."""
    dest.mkdir(parents=True, exist_ok=True)
    fetched = []
    for item in sorted(wanted, key=lambda w: w["file"]):
        target = dest / item["file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        _fetch(item["file"], [(_host(item["url"]), item["url"])], target, item["sha256"], cache)
        fetched.append({"file": item["file"], "url": item["url"], "sha256": item["sha256"]})
    listing.mkdir(parents=True, exist_ok=True)
    (listing / "fetched.json").write_text(json.dumps(fetched, indent=1) + "\n", encoding="utf-8")


def main() -> None:
    step, *args = sys.argv[1:]
    if step == "inventory":
        inventory(Path(args[0]), Path(args[1]))
    elif step == "ubuntu":
        ubuntu_sources(json.loads(Path(args[0]).read_text(encoding="utf-8")), Path(args[1]), Path(args[2]),
                       Path(args[3]))
    elif step == "pypi":
        pypi_sources(json.loads(Path(args[0]).read_text(encoding="utf-8")), Path(args[1]), Path(args[2]))
    elif step == "bundled":
        bundled_sources(json.loads(Path(args[0]).read_text(encoding="utf-8")), Path(args[1]), Path(args[2]),
                        Path(args[3]))
    else:
        raise SystemExit(f"no step {step!r}")


if __name__ == "__main__":
    main()
