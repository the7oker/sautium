#!/usr/bin/env python3
"""The macOS PostgreSQL asset (MAC-PG-1, docs/RELEASING.md § The macOS
PostgreSQL asset): EDB's universal PostgreSQL for macOS cut to what a node
runs, with the pgvector build-pgvector.sh made, one archive per architecture.

    pack.py <EDB's zip> <build-pgvector.sh's folder> <out folder> --release N

From the zip, by its pinned sha256: the binaries the launcher and the backup
run, the server's modules but the procedural languages Sautium never loads
(each links a system Perl, Tcl or Python), share/postgresql, and the
libraries those load, found by their load commands, never by a list. Each
Mach-O is thinned to the architecture by copying its slice: a universal
binary signs each slice on its own, so EDB's signatures (and the linker's on
pgvector's arm64 slice) stay whole. EDB's licence files travel inside, with
pgvector's and a MANIFEST.json of every file's sha256.

Every Mach-O is held to what a node needs, or the pack stops: its slice is
the architecture's; its minimum macOS is at most the launcher's (14.0);
every library it loads is @rpath/ (and found in the tree) or the system's
(/usr/lib, /System); its rpaths are relative to itself; a signature, where
there is one, matches the slice's pages, and an arm64 slice has one (macOS
runs no unsigned arm64 code).

The archive is reproducible: entries sorted, one fixed time, owner and mode
normalised, xz at one preset, so the same inputs give the same bytes on any
machine whose xz encodes alike (macOS's Python 3.9 and conda's 3.13 with its
liblzma gave the same bytes for release 1). Beside the archives it writes macos_pg.json, the digest
scripts/macos-pg-publish.sh uploads by and copies into desktop/macos_pg.json.
Pure Python 3.9+, no dependency.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import lzma
import posixpath
import re
import struct
import stat
import sys
import tarfile
import zipfile
from pathlib import Path

EDB = {"version": "18.7-1",
       "url": "https://get.enterprisedb.com/postgresql/postgresql-18.7-1-osx-binaries.zip",
       "sha256": "402d1542735f2ad562517a30d73a6c3cc5ebbdf46530ecf7a5cdb5cac27f2da4"}
PGVECTOR = {"version": "1.0.0",
            "url": "https://github.com/pgvector/pgvector/archive/refs/tags/v1.0.0.tar.gz",
            "sha256": "4c51677b5620bce4544f06b34e354805ce05662be58927ae6119ce54c4d15952"}
RELEASES = "https://github.com/the7oker/sautium/releases/download"

ARCHES = {"arm64": 0x0100000C, "x86_64": 0x01000007}
# What the launcher (desktop/db_init) and the backup (backend/backup.py,
# desktop/restore.py) run
BINS = ("postgres", "pg_ctl", "initdb", "pg_dump", "pg_restore", "psql", "pg_controldata")
NOTICES = ("server_license.txt", "commandlinetools_3rd_party_licenses.txt")
# plperl, pltcl, plpython3 and their transforms (bool_plperl, jsonb_plpython3…)
_PL = re.compile(r"[/_]pl(perl|tcl|python3)\.dylib$")
MINOS_MAX = (14, 0, 0)
# One time for every entry: 2025-11-12T00:00:00Z (meant as EDB's 18.7-1 day,
# 2026-11-12, and a year off; release 1's bytes carry it, so it stays)
MTIME = 1762905600
XZ_PRESET = 9

FAT_MAGIC, FAT_MAGIC_64, MH_MAGIC_64 = 0xCAFEBABE, 0xCAFEBABF, 0xFEEDFACF
LC_REQ_DYLD = 0x80000000
LC_LOADS = {0xC, 0x18 | LC_REQ_DYLD, 0x1F | LC_REQ_DYLD, 0x20, 0x23 | LC_REQ_DYLD}
LC_RPATH = 0x1C | LC_REQ_DYLD
LC_CODE_SIGNATURE = 0x1D
LC_VERSION_MIN_MACOSX, LC_BUILD_VERSION = 0x24, 0x32
CS_SUPERBLOB, CS_CODEDIRECTORY = 0xFADE0CC0, 0xFADE0C02
CS_HASHES = {1: hashlib.sha1, 2: hashlib.sha256, 3: hashlib.sha256, 4: hashlib.sha384}


class PackError(RuntimeError):
    """An input that is not what the pack takes, or a Mach-O a node cannot run."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_macho(data: bytes) -> bool:
    return len(data) >= 4 and (struct.unpack(">I", data[:4])[0] in (FAT_MAGIC, FAT_MAGIC_64)
                               or struct.unpack("<I", data[:4])[0] == MH_MAGIC_64)


def thin(data: bytes, arch: str, name: str) -> bytes:
    """`data`'s slice for `arch`, its bytes as they are."""
    magic, count = struct.unpack(">II", data[:8])
    if magic in (FAT_MAGIC, FAT_MAGIC_64):
        entry, fmt = (20, ">iiIII") if magic == FAT_MAGIC else (32, ">iiQQII")
        for i in range(count):
            cputype, _, offset, size = struct.unpack_from(fmt, data, 8 + i * entry)[:4]
            if cputype == ARCHES[arch]:
                return data[offset:offset + size]
        raise PackError(f"{name} has no {arch} slice")
    if struct.unpack_from("<i", data, 4)[0] != ARCHES[arch]:
        raise PackError(f"{name} is a thin Mach-O of another architecture")
    return data


def _version(v: int) -> tuple:
    return (v >> 16, (v >> 8) & 0xFF, v & 0xFF)


def read_macho(data: bytes, name: str) -> dict:
    """A thin 64-bit Mach-O's cputype, minimum macOS, the libraries it
    loads, its rpaths and its code signature's (offset, size), if any."""
    magic, cputype, _, _, ncmds, _ = struct.unpack_from("<IiiIII", data)
    if magic != MH_MAGIC_64:
        raise PackError(f"{name} is not a 64-bit Mach-O")
    info = {"cputype": cputype, "minos": None, "loads": [], "rpaths": [], "signature": None}
    at = 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, at)
        if cmd in LC_LOADS or cmd == LC_RPATH:
            offset = struct.unpack_from("<I", data, at + 8)[0]
            text = data[at + offset:at + size].split(b"\0", 1)[0].decode()
            info["loads" if cmd in LC_LOADS else "rpaths"].append(text)
        elif cmd == LC_BUILD_VERSION:
            platform, minos = struct.unpack_from("<II", data, at + 8)
            if platform == 1:                       # PLATFORM_MACOS
                info["minos"] = _version(minos)
        elif cmd == LC_VERSION_MIN_MACOSX:
            info["minos"] = _version(struct.unpack_from("<I", data, at + 8)[0])
        elif cmd == LC_CODE_SIGNATURE:
            info["signature"] = struct.unpack_from("<II", data, at + 8)
        at += size
    return info


def check_signature(data: bytes, where: tuple, name: str) -> None:
    """Every CodeDirectory's code-page hashes against the slice's pages: a
    slice copied whole keeps them; one the pack broke does not."""
    offset, size = where
    blob = data[offset:offset + size]
    magic, _, count = struct.unpack_from(">III", blob)
    if magic != CS_SUPERBLOB:
        raise PackError(f"{name}: its code signature is no SuperBlob")
    directories = 0
    for i in range(count):
        _, at = struct.unpack_from(">II", blob, 12 + i * 8)
        if struct.unpack_from(">I", blob, at)[0] != CS_CODEDIRECTORY:
            continue
        directories += 1
        (_, _, _, _, hash_offset, _, _, n_code, code_limit, hash_size, hash_type, _,
         page_shift) = struct.unpack_from(">IIIIIIIIIBBBB", blob, at)
        if hash_type not in CS_HASHES:
            raise PackError(f"{name}: a CodeDirectory hashes with type {hash_type}")
        page = 1 << page_shift if page_shift else code_limit
        for slot in range(n_code):
            start = slot * page
            want = blob[at + hash_offset + slot * hash_size:at + hash_offset + (slot + 1) * hash_size]
            got = CS_HASHES[hash_type](data[start:min(start + page, code_limit)]).digest()[:hash_size]
            if got != want:
                raise PackError(f"{name}: page {slot} does not match its code signature")
    if not directories:
        raise PackError(f"{name}: its code signature holds no CodeDirectory")


def check_macho(data: bytes, arch: str, name: str) -> dict:
    info = read_macho(data, name)
    if info["cputype"] != ARCHES[arch]:
        raise PackError(f"{name} is not {arch}")
    if info["minos"] is None or info["minos"] > MINOS_MAX:
        raise PackError(f"{name} needs macOS {info['minos']}, above the launcher's "
                        f"{'.'.join(map(str, MINOS_MAX[:2]))}")
    for path in info["loads"]:
        if not path.startswith(("@rpath/", "/usr/lib/", "/System/Library/")):
            raise PackError(f"{name} loads {path}, outside @rpath, /usr/lib and /System")
    for path in info["rpaths"]:
        if not path.startswith(("@loader_path", "@executable_path")):
            raise PackError(f"{name} looks for its libraries in {path}")
    if info["signature"] is not None:
        check_signature(data, info["signature"], name)
    elif arch == "arm64":
        raise PackError(f"{name}'s arm64 slice is not signed: macOS will not run it")
    return info


def _resolve(lib: str, image: str, rpaths: list, executable_rpaths: list, members: set) -> str:
    """The tree's file an image's `@rpath/…` names: its own rpaths first,
    then the executable's, the order dyld takes for a module postgres loads."""
    for base, rpath in [(image, r) for r in rpaths] + [("pgsql/bin/postgres", r) for r in executable_rpaths]:
        where = rpath.replace("@loader_path", posixpath.dirname(base)).replace(
            "@executable_path", "pgsql/bin")
        path = posixpath.normpath(posixpath.join(where, lib[len("@rpath/"):]))
        if path in members:
            return path
    raise PackError(f"{image} loads {lib}, which is in none of its rpaths")


def read_inputs(edb_zip: Path, pgvector: Path) -> tuple[dict, dict]:
    """The tree's files {path: (bytes, executable)} as EDB and the pgvector
    build give them (universal), and the build's record."""
    data = edb_zip.read_bytes()
    if sha256(data) != EDB["sha256"]:
        raise PackError(f"{edb_zip} is not EDB's {EDB['version']} zip (sha256 {sha256(data)})")
    build = json.loads((pgvector / "BUILD.json").read_text(encoding="utf-8"))
    if build["source"] != PGVECTOR:
        raise PackError(f"{pgvector} is not a build of pgvector {PGVECTOR['version']} from its pin")
    zf = zipfile.ZipFile(io.BytesIO(data))
    members = {i.filename: i for i in zf.infolist() if not i.is_dir()}

    def take(path: str) -> tuple:
        info = members.get(path)
        if info is None:
            raise PackError(f"{edb_zip} has no {path}")
        mode = info.external_attr >> 16
        # zf.read gives a link's target as its bytes: a file the tree would carry as text
        if stat.S_ISLNK(mode):
            raise PackError(f"{path} is a symbolic link in {edb_zip}: the pack takes files only")
        return zf.read(info), bool(mode & 0o100)

    tree = {}
    for b in BINS:
        tree[f"pgsql/bin/{b}"] = take(f"pgsql/bin/{b}")
    for path in members:
        if path.startswith("pgsql/share/postgresql/"):
            tree[path] = take(path)
        elif (path.startswith("pgsql/lib/postgresql/") and path.count("/") == 3
              and path.endswith(".dylib") and not _PL.search(path)):
            tree[path] = take(path)
    for name in NOTICES:
        tree[f"pgsql/{name}"] = take(f"pgsql/{name}")

    tree["pgsql/lib/postgresql/vector.dylib"] = ((pgvector / "lib" / "vector.dylib").read_bytes(), False)
    for f in sorted((pgvector / "share" / "extension").iterdir()):
        tree[f"pgsql/share/postgresql/extension/{f.name}"] = (f.read_bytes(), False)
    tree["pgsql/pgvector_license.txt"] = ((pgvector / "LICENSE").read_bytes(), False)
    if sha256(tree["pgsql/lib/postgresql/vector.dylib"][0]) != build["dylib_sha256"]:
        raise PackError(f"{pgvector}/lib/vector.dylib is not the one its BUILD.json records")

    # The libraries the tree loads, by their load commands, read off the arm64
    # slices (EDB builds both in one pass; pack() holds each architecture's
    # own slices to the tree it finds here)
    executable = read_macho(thin(tree["pgsql/bin/postgres"][0], "arm64", "postgres"), "postgres")["rpaths"]
    queue = [p for p, (blob, _) in tree.items() if is_macho(blob)]
    seen = set(queue)
    while queue:
        image = queue.pop()
        info = read_macho(thin(tree[image][0], "arm64", image), image)
        for lib in info["loads"]:
            if not lib.startswith("@rpath/"):
                continue
            path = _resolve(lib, image, info["rpaths"], executable, set(members) | set(tree))
            if path not in seen:
                seen.add(path)
                tree[path] = take(path)
                queue.append(path)
    return tree, build


def pack(tree: dict, build: dict, arch: str) -> bytes:
    """One architecture's tar.xz of `tree`, every Mach-O thinned and checked."""
    files, images = {}, {}
    for path, (blob, executable) in tree.items():
        if is_macho(blob):
            blob = thin(blob, arch, path)
            images[path] = check_macho(blob, arch, path)
            executable = executable or path.startswith("pgsql/bin/")
        files[path] = (blob, executable)
    # Every library this architecture's slices load is in its tree
    for path, info in images.items():
        for lib in info["loads"]:
            if lib.startswith("@rpath/"):
                _resolve(lib, path, info["rpaths"], images["pgsql/bin/postgres"]["rpaths"], set(files))
    manifest = {
        "arch": arch,
        "postgresql": {"version": EDB["version"], "source": EDB["url"], "sha256": EDB["sha256"]},
        "pgvector": {"version": PGVECTOR["version"], "source": PGVECTOR["url"],
                     "sha256": PGVECTOR["sha256"], "built_with": build["built_with"],
                     "universal_dylib_sha256": build["dylib_sha256"]},
        "files": {p: sha256(b) for p, (b, _) in sorted(files.items())},
    }
    files["pgsql/MANIFEST.json"] = ((json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode(), False)

    folders = sorted({posixpath.dirname(p) for p in files} | {"pgsql"})
    for f in list(folders):
        while f:
            f = posixpath.dirname(f)
            if f and f not in folders:
                folders.append(f)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tf:
        for name in sorted(set(folders)):
            tf.addfile(_entry(name, tarfile.DIRTYPE, 0o755, 0))
        for name in sorted(files):
            blob, executable = files[name]
            tf.addfile(_entry(name, tarfile.REGTYPE, 0o755 if executable else 0o644, len(blob)),
                       io.BytesIO(blob))
    return lzma.compress(out.getvalue(), format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64,
                         preset=XZ_PRESET)


def _entry(name: str, kind: bytes, mode: int, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.size, info.mtime = kind, mode, size, MTIME
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("edb_zip", type=Path)
    parser.add_argument("pgvector", type=Path, help="the folder build-pgvector.sh wrote")
    parser.add_argument("out", type=Path)
    parser.add_argument("--release", type=int, required=True, help="N of the release macos-pg-N")
    args = parser.parse_args(argv)
    try:
        tree, build = read_inputs(args.edb_zip, args.pgvector)
        args.out.mkdir(parents=True, exist_ok=True)
        assets = {}
        for arch in ARCHES:
            name = f"pg-macos-{arch}.tar.xz"
            blob = pack(tree, build, arch)
            (args.out / name).write_bytes(blob)
            assets[arch] = {"url": f"{RELEASES}/macos-pg-{args.release}/{name}",
                            "sha256": sha256(blob), "size": len(blob)}
            print(f"{name}: {len(blob)} bytes, sha256 {assets[arch]['sha256']}")
    except PackError as e:
        print(f"pack.py: {e}", file=sys.stderr)
        return 1
    digest = {"release": args.release, "postgresql": EDB["version"],
              "pgvector": PGVECTOR["version"], "assets": assets}
    (args.out / "macos_pg.json").write_text(json.dumps(digest, indent=2) + "\n", encoding="utf-8")
    print(f"{len(tree)} files a tree; digest in {args.out / 'macos_pg.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
