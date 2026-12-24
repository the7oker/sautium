"""The libraries a wheel carries (scripts/image_sources.py): every ELF file a
distribution's RECORD names that is not one of its extension modules is
identified through scripts/bundled_libraries.json — a copyleft one with the
source of the version it carries, a permissive one with its licence text —
and whatever the table does not know is listed as unknown, by name. ELF
files made here, byte by byte; the table's own rows checked whole.

And the sources fetched for them: a superseded Ubuntu source package by
Launchpad's publishing record, from its librarian or Ubuntu's snapshot,
against a fake web."""

import hashlib
import http.server
import importlib.util
import io
import json
import re
import struct
import threading
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "scripts" / "bundled_libraries.json"
DOCKERFILE = ROOT / "backend" / "Dockerfile.mac"


def _module():
    spec = importlib.util.spec_from_file_location("sautium_image_sources", ROOT / "scripts" / "image_sources.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sources = _module()


def elf(*, soname=None, exports=(), comment=None, debuglink=None, build_id=None, program=False,
        data=b"") -> bytes:
    """A little-endian ELF64 shared object (or, with `program`, one that
    names an interpreter) with the sections image_sources reads."""
    sections = [("", 0, b"", 0)]
    dynstr = b"\0"
    offsets = {}
    for name in [soname, *exports]:
        if name:
            offsets[name] = len(dynstr)
            dynstr += name.encode() + b"\0"
    sections.append((".dynstr", 3, dynstr, 0))
    dynamic = (struct.pack("<qQ", 14, offsets[soname]) if soname else b"") + struct.pack("<qQ", 0, 0)
    sections.append((".dynamic", 6, dynamic, 1))
    symbols = b"\0" * 24 + b"".join(struct.pack("<IBBHQQ", offsets[n], 0x12, 0, 1, 0, 0) for n in exports)
    sections.append((".dynsym", 11, symbols, 1))
    if comment is not None:
        sections.append((".comment", 1, comment.encode() + b"\0", 0))
    if debuglink is not None:
        sections.append((".gnu_debuglink", 1, debuglink.encode() + b"\0\0\0\0\0", 0))
    if build_id is not None:
        raw = bytes.fromhex(build_id)
        sections.append((".note.gnu.build-id", 7, struct.pack("<III", 4, len(raw), 3) + b"GNU\0" + raw, 0))
    sections.append((".rodata", 1, data, 0))
    names = b"\0"
    name_at = []
    for name, *_ in sections:
        name_at.append(len(names) if name else 0)
        if name:
            names += name.encode() + b"\0"
    name_at.append(len(names))
    names += b".shstrtab\0"
    sections.append((".shstrtab", 3, names, 0))
    phnum = 1 if program else 0
    body = bytearray(64 + 56 * phnum)
    placed = []
    for _, kind, content, link in sections:
        placed.append((len(body), len(content)))
        body += content
    shoff = len(body)
    for i, (_, kind, content, link) in enumerate(sections):
        offset, size = placed[i]
        entry_size = {6: 16, 11: 24}.get(kind, 0)
        body += struct.pack("<IIQQQQIIQQ", name_at[i], kind, 0, 0, offset if i else 0, size, link, 0, 1, entry_size)
    struct.pack_into("<16sHHIQQQIHHHHHH", body, 0, b"\x7fELF\x02\x01\x01" + b"\0" * 9, 3, 62, 1, 0,
                     64 if program else 0, shoff, 0, 64, 56, phnum, 64, len(sections), len(sections) - 1)
    if program:
        struct.pack_into("<IIQQQQQQ", body, 64, 3, 4, 0, 0, 0, 0, 0, 1)
    return bytes(body)


def test_the_elf_reader_says_what_a_file_says_of_itself(tmp_path):
    lib = tmp_path / "libgomp-0a1b2c3d.so.1.0.0"
    lib.write_bytes(elf(soname="libgomp-0a1b2c3d.so.1.0.0", comment="GCC: (GNU) 13.3.0\0GCC: (GNU) 8.5.0 20210514",
                        debuglink="libgomp.so.1.0.0-8.5.0-28.el8_10.alma.1.x86_64.debug", build_id="ab" * 20))
    assert sources.elf_facts(lib) == {
        "soname": "libgomp-0a1b2c3d.so.1.0.0", "program": False, "extension": False, "gcc": ["13.3.0", "8.5.0"],
        "debuglink": "libgomp.so.1.0.0-8.5.0-28.el8_10.alma.1.x86_64.debug", "build_id": "ab" * 20}
    module = tmp_path / "_core.cpython-311-x86_64-linux-gnu.so"
    module.write_bytes(elf(exports=["PyInit__core"]))
    assert sources.elf_facts(module)["extension"]
    # a package whose __init__ is an extension module: its init is named for the package
    (tmp_path / "pkg").mkdir()
    init = tmp_path / "pkg" / "__init__.cpython-311-x86_64-linux-gnu.so"
    init.write_bytes(elf(exports=["PyInit_pkg"]))
    assert sources.elf_facts(init)["extension"]
    # a PyInit of another name is not this file's: a library that happens to define one is a library
    other = tmp_path / "_C.so"
    other.write_bytes(elf(exports=["PyInit_elsewhere"]))
    assert not sources.elf_facts(other)["extension"]
    program = tmp_path / "protoc"
    program.write_bytes(elf(program=True))
    assert sources.elf_facts(program)["program"]
    (tmp_path / "notes.so").write_bytes(b"\x7fELF")
    (tmp_path / "text.so").write_text("not a library")
    assert sources.elf_facts(tmp_path / "notes.so") is None and sources.elf_facts(tmp_path / "text.so") is None


GOMP_SOURCE = {"url": "https://example.invalid/gcc-8.5.0-28.el8_10.alma.1.src.rpm", "sha256": "1" * 64}
SNDFILE_SOURCE = {"url": "https://example.invalid/libsndfile-1.2.2.tar.xz", "sha256": "2" * 64}
PNG_TEXT = {"url": "https://example.invalid/libpng-LICENSE", "sha256": "3" * 64, "file": "libpng-LICENSE"}
SMALL_TABLE = [
    {"name": r"libgomp\.so\.1(\.0\.0)?", "project": "libgomp", "licence": "GPL-3.0-or-later WITH GCC-exception-3.1",
     "copyleft": True, "version": ["debuglink", "gcc"], "sources": {"8.5.0-28.el8_10.alma.1": GOMP_SOURCE}},
    {"name": r"libgfortran\.so\.5(\.0\.0)?", "project": "libgfortran", "licence": "GPL-3.0-or-later",
     "copyleft": True, "version": ["debuglink", "build_id"], "build_ids": {"cd" * 20: "8.3.1-2.1.1.el7"},
     "sources": {"8.3.1-2.1.1.el7": GOMP_SOURCE}},
    {"name": r"libsndfile\.so\.1", "project": "libsndfile", "licence": "LGPL-2.1-or-later", "copyleft": True,
     "version": ["string"], "string": "libsndfile-([0-9.]+[0-9])", "sources": {"1.2.2": SNDFILE_SOURCE}},
    {"name": r"libpng16\.so\.16(\.[0-9]+)*", "project": "libpng", "licence": "libpng-2.0", "copyleft": False,
     "texts": ["^LIBPNG$"], "text": PNG_TEXT},
    {"name": r"_ops\.so", "of": ["alpha"], "own": True, "project": "alpha's own", "licence": "MIT",
     "copyleft": False},
]


def _distribution(site: Path, name: str, files: dict, licence: str = "") -> None:
    """A distribution installed in `site`: its METADATA, its files, a RECORD naming them."""
    info = site / f"{name}-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.4\nName: {name}\nVersion: 1.0\nLicense-Expression: MIT\n")
    files = {**files, f"{info.name}/licenses/LICENSE": licence.encode()} if licence else dict(files)
    for path, content in files.items():
        (site / path).parent.mkdir(parents=True, exist_ok=True)
        (site / path).write_bytes(content)
    (info / "RECORD").write_text("\n".join(f"{p},," for p in [f"{info.name}/METADATA", *files]) + "\n")


def _bundled(site: Path, table=SMALL_TABLE) -> dict:
    return {p["name"]: p for p in sources.python_packages(site, table)}


def test_every_library_a_wheel_carries_is_identified_and_its_own_extension_modules_are_not(tmp_path):
    _distribution(tmp_path, "alpha", {
        # grafted by auditwheel, its build named in its debug link: copyleft, the source of that build
        "alpha.libs/libgomp-0a1b2c3d.so.1.0.0": elf(
            soname="libgomp-0a1b2c3d.so.1.0.0", debuglink="libgomp.so.1.0.0-8.5.0-28.el8_10.alma.1.x86_64.debug"),
        # grafted twice: two hashes; the version by the build id the table pins
        "alpha.libs/libgfortran-040039e1-0352e75f.so.5.0.0": elf(
            soname="libgfortran-040039e1-0352e75f.so.5.0.0", debuglink="libgfortran.so.5.0.0.debug",
            build_id="cd" * 20),
        # shipped as data, outside any .libs/: caught all the same, its version its own string
        "_alpha_data/libsndfile_x86_64.so": elf(soname="libsndfile.so.1", data=b"\0libsndfile-1.2.2\0"),
        # permissive, its text in the wheel's own licence file
        "alpha.libs/libpng16-1d1ba958.so.16.58.0": elf(soname="libpng16-1d1ba958.so.16.58.0"),
        # the distribution's own extension modules: not counted
        "alpha/_core.cpython-311-x86_64-linux-gnu.so": elf(exports=["PyInit__core"]),
        "alpha/__init__.abi3.so": elf(exports=["PyInit_alpha"]),
        # the distribution's own library, loaded by hand: counted, under its own licence
        "alpha/_ops.so": elf(),
        "alpha/__init__.py": b"",
    }, licence="MIT\n\nLIBPNG\n\nPNG Reference Library License version 2\n")
    found = _bundled(tmp_path)["alpha"]
    assert [b["file"] for b in found["bundled"]] == [
        "_alpha_data/libsndfile_x86_64.so", "alpha.libs/libgfortran-040039e1-0352e75f.so.5.0.0",
        "alpha.libs/libgomp-0a1b2c3d.so.1.0.0", "alpha.libs/libpng16-1d1ba958.so.16.58.0", "alpha/_ops.so"]
    by_name = {b["name"]: b for b in found["bundled"]}
    assert by_name["libgomp.so.1.0.0"] == {
        "file": "alpha.libs/libgomp-0a1b2c3d.so.1.0.0", "name": "libgomp.so.1.0.0", "project": "libgomp",
        "licence": "GPL-3.0-or-later WITH GCC-exception-3.1", "copyleft": True,
        "version": "8.5.0-28.el8_10.alma.1", "source": GOMP_SOURCE}
    assert (by_name["libgfortran.so.5.0.0"]["version"], by_name["libsndfile.so.1"]["version"]) == (
        "8.3.1-2.1.1.el7", "1.2.2")
    licence_file = "alpha-1.0.dist-info/licenses/LICENSE"
    assert by_name["libpng16.so.16.58.0"] == {
        "file": "alpha.libs/libpng16-1d1ba958.so.16.58.0", "name": "libpng16.so.16.58.0", "project": "libpng",
        "licence": "libpng-2.0", "copyleft": False, "licence_file": licence_file}
    assert "source" not in by_name["libpng16.so.16.58.0"]
    assert by_name["_ops.so"]["licence_file"] == licence_file
    assert found["licence_texts"] == {licence_file: "MIT\n\nLIBPNG\n\nPNG Reference Library License version 2\n"}
    assert not any("unknown" in b for b in found["bundled"])


def test_a_permissive_library_whose_wheel_holds_no_text_takes_the_tables(tmp_path):
    _distribution(tmp_path, "beta", {"beta.libs/libpng16.499f6a6c.so.16": elf(soname="libpng16.so.16")},
                  licence="BSD-3-Clause, and nothing about PNG")
    (library,) = _bundled(tmp_path)["beta"]["bundled"]
    assert library["name"] == "libpng16.so.16" and library["licence_text"] == PNG_TEXT


@pytest.mark.parametrize("files, what", [
    ({"gamma.libs/libmystery-12345678.so.1": elf(soname="libmystery-12345678.so.1")},
     "no row of the table names it"),
    # a library of the same name in another distribution than the one the row is about
    ({"gamma/_ops.so": elf()}, "no row of the table names it"),
    # a GCC runtime whose debug link names no build, whose build id the table does not pin
    ({"gamma.libs/libgfortran-0a1b2c3d.so.5.0.0": elf(soname="libgfortran-0a1b2c3d.so.5.0.0",
                                                      debuglink="libgfortran.so.5.0.0.debug", build_id="ee" * 20)},
     "its version: the library names none"),
    # a version string that says two versions is no version
    ({"gamma/libsndfile.so": elf(soname="libsndfile.so.1", data=b"libsndfile-1.2.2\0libsndfile-1.0.31\0")},
     "its version: the library names none"),
    # a version the table holds no source of
    ({"gamma.libs/libgomp-0a1b2c3d.so.1.0.0": elf(debuglink="libgomp.so.1.0.0-8.5.0-99.el8.x86_64.debug")},
     "the source of version 8.5.0-99.el8: the table has none"),
    # a permissive library whose text is neither in the wheel nor in the table
    ({"gamma.libs/libpng16-1d1ba958.so.16": elf(soname="libpng16.so.16")}, "its licence text"),
], ids=["an unknown soname", "another distribution's own library", "an unknown build", "two versions",
        "a version with no source", "no licence text"])
def test_what_the_table_does_not_know_is_listed_as_unknown_by_name(tmp_path, files, what):
    table = [dict(row, text=None) if row["name"].startswith("libpng") else row for row in SMALL_TABLE]
    table = [{k: v for k, v in row.items() if v is not None} for row in table]
    _distribution(tmp_path, "gamma", files)
    (library,) = _bundled(tmp_path, table)["gamma"]["bundled"]
    assert library["file"] == next(iter(files)) and library["unknown"].startswith(what), library


MPG123_SOURCE = {"url": "https://example.invalid/mpg123-1.32.3.tar.bz2", "sha256": "4" * 64}
OGG_TEXT = {"url": "https://example.invalid/ogg-COPYING", "sha256": "5" * 64, "file": "libogg-1.3.5-COPYING"}
LINKED = [{"project": "mpg123", "licence": "LGPL-2.1-only", "copyleft": True, "version": "1.32.3",
           "source": MPG123_SOURCE},
          {"project": "libogg", "licence": "BSD-3-Clause", "copyleft": False, "version": "1.3.5", "text": OGG_TEXT}]


def test_what_is_linked_into_a_library_is_named_by_the_build_its_bytes_are(tmp_path):
    """A library others are linked into statically names none of them in
    its headers: the row names them for a build, the build by the file's
    digest — and a build the row does not know is unknown, whatever version
    the library says."""
    known = elf(soname="libsndfile.so.1", data=b"libsndfile-1.2.2\0mpg123 inside\0")
    other = elf(soname="libsndfile.so.1", data=b"libsndfile-1.2.2\0built another day\0")
    row = dict(SMALL_TABLE[2], static=[{"build": "the wheel's own", "digests": [hashlib.sha256(known).hexdigest()],
                                        "linked": LINKED}])
    _distribution(tmp_path, "soundfile", {"_soundfile_data/libsndfile_x86_64.so": known})
    (library,) = _bundled(tmp_path, [row])["soundfile"]["bundled"]
    # the library's own version and source as before, and beside them what is inside it
    assert (library["version"], library["source"]) == ("1.2.2", SNDFILE_SOURCE) and "unknown" not in library
    assert library["static"] == [
        {"project": "mpg123", "licence": "LGPL-2.1-only", "copyleft": True, "version": "1.32.3",
         "source": MPG123_SOURCE},
        {"project": "libogg", "licence": "BSD-3-Clause", "copyleft": False, "version": "1.3.5",
         "licence_text": OGG_TEXT}]
    (tmp_path / "_soundfile_data" / "libsndfile_x86_64.so").write_bytes(other)
    (library,) = _bundled(tmp_path, [row])["soundfile"]["bundled"]
    assert library["unknown"] == ("the libraries linked into it: the table names them for no build with this "
                                  f"file's digest ({hashlib.sha256(other).hexdigest()})")
    assert "static" not in library and "source" not in library


def test_the_gcc_release_is_the_newest_its_comment_names(tmp_path):
    table = [dict(SMALL_TABLE[0], sources={"13.3.0": GOMP_SOURCE})]
    _distribution(tmp_path, "torch", {"torch/lib/libgomp.so.1": elf(
        soname="libgomp.so.1", comment="GCC: (GNU) 13.3.0\0GCC: (GNU) 8.5.0 20210514 (Red Hat 8.5.0-28)")})
    (library,) = _bundled(tmp_path, table)["torch"]["bundled"]
    assert library["version"] == "13.3.0"


def test_the_tables_rows_are_complete():
    rows = sources.load_table(TABLE)
    names = [row["name"] for row in rows]
    assert len(names) == len(set(names))
    for row in rows:
        re.compile(row["name"])
        assert {"project", "licence", "copyleft"} <= set(row), row["name"]
        for build in row.get("static", []):
            assert build["build"] and build["linked"], row["name"]
            assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in build["digests"]), row["name"]
            for part in build["linked"]:
                assert {"project", "licence", "copyleft", "version"} <= set(part), part
                pin = part["source"] if part["copyleft"] else part["text"]
                assert ("source" in part) != ("text" in part), part["project"]
                assert pin["url"].startswith("https://") and re.fullmatch(r"[0-9a-f]{64}", pin["sha256"])
        if row["copyleft"]:
            assert row["version"] and set(row["version"]) <= {"debuglink", "build_id", "digest", "gcc", "string"}
            assert row["sources"], row["name"]
            for version, source in row.get("sources", {}).items():
                assert source["url"].startswith("https://") and re.fullmatch(r"[0-9a-f]{64}", source["sha256"])
            pinned = [*row.get("build_ids", {}).values(), *row.get("digests", {}).values()]
            assert set(pinned) <= set(row.get("sources", {})), row["name"]
        else:
            assert row.get("texts") or row.get("text") or row.get("own"), row["name"]
            if "text" in row:
                assert row["text"]["url"].startswith("https://") and re.fullmatch(r"[0-9a-f]{64}",
                                                                                   row["text"]["sha256"])


@pytest.mark.parametrize("name, plain", [
    ("libgfortran-040039e1-0352e75f.so.5.0.0", "libgfortran.so.5.0.0"),
    ("libscipy_openblas64_-32a4b2a6.so", "libscipy_openblas64_.so"),
    ("libpng16.499f6a6c.so.16", "libpng16.so.16"),
    ("libgomp.so.1", "libgomp.so.1"),
])
def test_a_repair_tools_hash_is_not_part_of_a_librarys_name(name, plain):
    assert sources._REPAIR_HASH.sub("", name) == plain


def test_the_shipped_table_identifies_what_the_measured_wheels_carry(tmp_path):
    """Rows the 2026-12-02 inventory of the published images met, each by the
    way its library names its version."""
    table = sources.load_table(TABLE)
    _distribution(tmp_path, "scipy", {
        "scipy.libs/libgfortran-040039e1-0352e75f.so.5.0.0": elf(
            soname="libgfortran-040039e1-0352e75f.so.5.0.0", debuglink="libgfortran.so.5.0.0.debug",
            build_id="5bbe74eb6855e0a2c043c0bec2f484bf3e9f14c0"),
        "scipy.libs/libquadmath-828275a7.so.0.0.0": elf(
            soname="libquadmath-828275a7.so.0.0.0",
            debuglink="libquadmath.so.0.0.0-8.5.0-26.el8_10.alma.1.x86_64.debug"),
        "scipy.libs/libscipy_openblas-6cdc3b4a.so": elf(soname="libscipy_openblas-6cdc3b4a.so"),
    }, licence="Name: OpenBLAS\nFiles: scipy.libs/libscipy_openblas*.so\n")
    _distribution(tmp_path, "soundfile", {
        "_soundfile_data/libsndfile_x86_64.so": elf(soname="libsndfile.so.1", data=b"libsndfile-1.2.2\0")})
    found = _bundled(tmp_path, table)
    versions = {(b["name"], b.get("version")): b for p in found.values() for b in p["bundled"]}
    assert set(versions) == {("libgfortran.so.5.0.0", "8.3.1-2.1.1.el7"),
                             ("libquadmath.so.0.0.0", "8.5.0-26.el8_10.alma.1"),
                             ("libscipy_openblas.so", None), ("libsndfile.so.1", None)}
    # soundfile's build links mpg123, LAME and the Xiph codecs into it: a
    # libsndfile that is not one of the builds the row names stops the build
    assert versions[("libsndfile.so.1", None)]["unknown"].startswith(
        "the libraries linked into it: the table names them for no build with this file's digest (")
    assert versions[("libgfortran.so.5.0.0", "8.3.1-2.1.1.el7")]["source"]["url"].endswith(
        "gcc-libraries-8.3.1-2.1.1.el7.src.rpm")
    assert versions[("libscipy_openblas.so", None)]["licence_file"] == "scipy-1.0.dist-info/licenses/LICENSE"


# -- the native files an npm package carries ---------------------------------------

GLIB = elf(soname="libglib-2.0.so.0")
GLIB_SOURCE = {"url": "https://example.invalid/glib-2.88.3.tar.xz", "sha256": "6" * 64}
NPM_TABLE = [
    {"name": r"libglib-2\.0\.so\.0", "of": ["@vendor/cli"], "project": "GLib", "licence": "LGPL-2.1-or-later",
     "copyleft": True, "version": ["digest"], "digests": {hashlib.sha256(GLIB).hexdigest(): "2.88.3"},
     "sources": {"2.88.3": GLIB_SOURCE}},
    {"name": r"libopus\.so\.0", "of": ["@vendor/cli"], "project": "Opus", "licence": "BSD-3-Clause",
     "copyleft": False, "texts": ["^Opus is"]},
    {"name": "cli", "of": ["@vendor/cli"], "project": "the CLI's own program", "licence": "Apache-2.0",
     "copyleft": False, "own": True},
]


def _npm_package(root: Path, name: str, files: dict, licence: str = "Apache-2.0") -> Path:
    """A package installed under the node_modules `root`: its package.json and its files."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "package.json").write_text(json.dumps({"name": name, "version": "1.0.0-linux-x64",
                                                     "license": licence}))
    for path, content in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(content if isinstance(content, bytes) else content.encode())
    return folder


def _npm(root: Path, table=NPM_TABLE) -> dict:
    return {p["name"]: p for p in sources.npm_packages([root], table)}


def test_an_npm_packages_native_files_are_identified_by_the_table(tmp_path):
    """Codex's shape: a native runtime folder with its own licenses/ and
    NOTICE beside the package's own program — the copyleft library's version
    by its bytes and its source from the table, the permissive one's text
    from the folder's licence files, the program under the package's own
    licence; a nested package's files are its own, never its parent's."""
    root = tmp_path / "node_modules"
    _npm_package(root, "@vendor/cli", {
        "LICENSE": "Apache License 2.0",
        "vendor/x86_64/bin/cli": elf(),
        "vendor/x86_64/voice/lib/libglib-2.0.so.0": GLIB,
        "vendor/x86_64/voice/lib/libopus.so.0": elf(soname="libopus.so.0"),
        "vendor/x86_64/voice/licenses/Opus.txt": "Opus is free software\n",
        "vendor/x86_64/voice/NOTICE.md": "GLib under the LGPL\n",
        "node_modules/nested/package.json": json.dumps({"name": "nested", "version": "2.0.0", "license": "MIT"}),
        "node_modules/nested/libmystery.so": elf(soname="libmystery.so"),
        "README.md": "words",
    })
    found = _npm(root)
    cli = found["@vendor/cli"]
    by_file = {b["file"]: b for b in cli["bundled"]}
    assert sorted(by_file) == ["vendor/x86_64/bin/cli", "vendor/x86_64/voice/lib/libglib-2.0.so.0",
                               "vendor/x86_64/voice/lib/libopus.so.0"]
    assert by_file["vendor/x86_64/voice/lib/libglib-2.0.so.0"] == {
        "file": "vendor/x86_64/voice/lib/libglib-2.0.so.0", "name": "libglib-2.0.so.0", "project": "GLib",
        "licence": "LGPL-2.1-or-later", "copyleft": True, "version": "2.88.3",
        "source": GLIB_SOURCE}
    assert by_file["vendor/x86_64/voice/lib/libopus.so.0"]["licence_file"] == "vendor/x86_64/voice/licenses/Opus.txt"
    assert by_file["vendor/x86_64/bin/cli"]["licence_file"] == "LICENSE"
    assert cli["licence_texts"] == {"LICENSE": "Apache License 2.0",
                                    "vendor/x86_64/voice/licenses/Opus.txt": "Opus is free software\n"}
    # the nested package is listed on its own, its library unknown to the table — and stops the build by name
    (mystery,) = found["nested"]["bundled"]
    assert (mystery["file"], mystery["unknown"]) == ("libmystery.so", "no row of the table names it")


def test_an_npm_package_that_says_nothing_of_its_native_files_leaves_them_unknown(tmp_path):
    """A build the table does not know, no licence text, no row: each file
    unknown by name, never a pass."""
    root = tmp_path / "node_modules"
    _npm_package(root, "@vendor/cli", {
        "vendor/lib/libglib-2.0.so.0": elf(soname="libglib-2.0.so.0", data=b"another build"),
        "vendor/lib/libopus.so.0": elf(soname="libopus.so.0"),
        "vendor/bin/cli": elf(),
        "vendor/codex-resources/libgstreamer-1.0.so.0": elf(soname="libgstreamer-1.0.so.0"),
    })
    unknown = {b["file"]: b["unknown"] for b in _npm(root)["@vendor/cli"]["bundled"]}
    assert unknown == {
        "vendor/lib/libglib-2.0.so.0": "its version: the library names none the table can read",
        "vendor/lib/libopus.so.0": "its licence text: neither the package's licence files nor the table hold it",
        "vendor/bin/cli": "its licence text: neither the package's licence files nor the table hold it",
        "vendor/codex-resources/libgstreamer-1.0.so.0": "no row of the table names it"}


CODEX_TAG = re.search(r"^ARG CODEX_RELEASE_TAG=(\S+)$", DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE)[1]


def test_the_codex_rows_are_the_pinned_releases():
    """The Codex CLI's platform package carries its own programs (static on
    musl), bubblewrap
    (LGPL-2.0-or-later, built from the Codex tree's vendored copy with libcap
    and musl linked in) and ripgrep (PCRE2 linked in; musl in the x86_64 build), measured on rust-v0.178.0's
    linux-x64 and linux-arm64 packages (LGPL-NPM-1, 2026-12-09; rust-v0.178.0's read 2026-12-24). bubblewrap's
    rows name builds by their bytes, so a Codex bump that moves the pin
    without them stops here, before images build would."""
    rows = {row["name"]: row for row in sources.load_table(TABLE) if row.get("of") == ["@openai/codex"]}
    assert set(rows) == {"codex|codex-code-mode-host", "bwrap", "rg"}
    bwrap = rows["bwrap"]
    assert (bwrap["licence"], bwrap["copyleft"], bwrap["version"]) == ("LGPL-2.0-or-later", True, ["digest"])
    assert set(bwrap["digests"].values()) == {CODEX_TAG} and len(bwrap["digests"]) == 2      # x86_64, aarch64
    assert bwrap["sources"][CODEX_TAG]["url"] == (f"https://github.com/openai/codex/archive/refs/tags/"
                                                  f"{CODEX_TAG}.tar.gz")
    (build,) = bwrap["static"]
    assert build["digests"] == list(bwrap["digests"]) and CODEX_TAG in build["build"]
    assert [(p["project"], p["version"], p["copyleft"]) for p in build["linked"]] == [
        ("libcap", "2.75", False), ("musl", "1.2.5", False)]
    # ripgrep: the x86_64 build static on musl, the aarch64 one ripgrep's own glibc build
    x86_64, aarch64 = rows["rg"]["static"]
    assert all(CODEX_TAG in build["build"] and len(build["digests"]) == 1 for build in (x86_64, aarch64))
    assert [(p["project"], p["version"]) for p in x86_64["linked"]] == [("PCRE2", "10.46"), ("musl", "1.2.5")]
    assert [(p["project"], p["version"]) for p in aarch64["linked"]] == [("PCRE2", "10.46")]
    own = rows["codex|codex-code-mode-host"]
    assert CODEX_TAG in own["text"]["url"] and CODEX_TAG in own["text"]["file"]
    (build,) = own["static"]
    assert CODEX_TAG in build["build"] and len(build["digests"]) == 4     # codex, code-mode-host × 2 arches
    assert [(p["project"], p["version"]) for p in build["linked"]] == [("musl", "1.2.5")]
    assert own["text"]["sha256"] == re.search(
        r"^ARG CODEX_LICENSE_SHA256=(\S+)$", DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE)[1]
    assert not any(re.fullmatch(row["name"], "codex-voice-host") for row in rows.values())


@pytest.mark.parametrize("dockerfile", ["Dockerfile.mac", "Dockerfile"])
def test_the_images_leave_codexs_voice_runtime_out(dockerfile):
    """GStreamer and GLib come with Codex for its TUI's voice alone: the
    image removes the folder in the same step that installs it, so no layer
    holds it — with `rm -r`, which fails when the folder is not there."""
    text = (ROOT / "backend" / dockerfile).read_text(encoding="utf-8")
    step = re.search(r"npm ci --prefix /opt/agents/codex [^\n]*\n([^\n]*)\n", text)
    assert step is not None
    assert step[1].strip() == ("&& rm -r /opt/agents/codex/node_modules/@openai/codex-linux-*/vendor/*/"
                               "codex-resources/voice \\")


def _text_pins(rows) -> list:
    """Every licence text the table pins, once: a permissive library's own,
    and those of the permissive libraries linked into another (musl into
    two builds, the same pin)."""
    pins = [*[row["text"] for row in rows if "text" in row],
            *[part["text"] for row in rows for build in row.get("static", []) for part in build["linked"]
              if "text" in part]]
    return [dict(pin) for pin in {tuple(sorted(pin.items())): pin for pin in pins}]


def test_soundfiles_libsndfile_names_what_its_build_links_in():
    """soundfile 0.14.0's wheels (manylinux_2_28, both architectures) ship
    libsndfile-binaries' build at a3e6f9769d0c byte for byte, and each file
    says its parts' versions itself (IMAGES-PREP-1, 2026-12-04): libsndfile
    1.2.2, mpg123 1.32.3, LAME 3.100, FLAC 1.4.3, Vorbis 1.3.7, Opus 1.4 —
    libogg says none, its 1.3.5 is the build recipe's. The two under the
    LGPL go with their sources, the Xiph four with their licence texts."""
    (row,) = [row for row in sources.load_table(TABLE) if row["project"] == "libsndfile"]
    (build,) = row["static"]
    assert build["digests"] == ["c872fb84af2afc0e96b603e0000f0f407af86c49ad1126f2785e5722c7bb27d7",   # x86_64
                                "e17f0ffff6d9469069bc71539f90cc1bfbcbbd87ad4a4fdb9507fd9627076493"]   # aarch64
    stated = {part["project"]: (part["licence"], part["version"], part["copyleft"]) for part in build["linked"]}
    assert stated == {"mpg123 (libmpg123)": ("LGPL-2.1-only", "1.32.3", True),
                      "LAME (libmp3lame)": ("LGPL-2.0-or-later", "3.100", True),
                      "FLAC (libFLAC)": ("BSD-3-Clause", "1.4.3", False),
                      "libogg": ("BSD-3-Clause", "1.3.5", False),
                      "libvorbis": ("BSD-3-Clause", "1.3.7", False),
                      "Opus (libopus)": ("BSD-3-Clause", "1.4", False)}
    fetched = {part["project"]: (part.get("source") or part["text"])["url"].rsplit("/", 1)[1]
               for part in build["linked"]}
    assert (fetched["mpg123 (libmpg123)"], fetched["LAME (libmp3lame)"]) == ("mpg123-1.32.3.tar.bz2",
                                                                            "lame-3.100.tar.gz")


def test_the_image_lays_in_every_licence_text_the_table_pins():
    """A permissive library's text goes with every copy of it — in the image
    itself, not only beside it in the sources: the image's `licences` stage
    fetches each text the table pins, by the table's digest, and nothing
    else; no two pins share a file name."""
    stage = DOCKERFILE.read_text(encoding="utf-8").split("\nFROM system AS licences\n", 1)[1].split("\n\n", 1)[0]
    laid = re.findall(r"&& fetch ([0-9a-f]{64}) (\S+) \\\n        (https://\S+)", stage)
    assert stage.count("fetch ") == len(laid)                              # every line of the list was read
    assert 'fetch() { curl -fsSLo "$2" --retry 3 "$3" && echo "$1  $2" | sha256sum -c -; }' in stage
    pins = _text_pins(sources.load_table(TABLE))
    assert sorted(laid) == sorted((pin["sha256"], pin["file"], pin["url"]) for pin in pins)
    assert len({pin["file"] for pin in pins}) == len(pins) == 26


class _Files(http.server.BaseHTTPRequestHandler):
    files: dict = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = type(self).files.get(self.path)
        if isinstance(body, list):
            body = body.pop(0)
        claimed = len(body or b"")
        if isinstance(body, tuple):                    # (its first bytes, the length the server claims)
            body, claimed = body
            self.close_connection = True
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Length", str(claimed))
        self.end_headers()
        self.wfile.write(body or b"")


@pytest.fixture
def served():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Files)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_the_bundled_sources_are_fetched_once_each_and_checked_against_their_digest(tmp_path, served):
    tarball, text = b"the source of libsndfile", b"the licence of libpng"
    _Files.files = {"/libsndfile-1.2.2.tar.xz": tarball, "/LICENSE": text}
    wanted = [{"url": f"{served}/libsndfile-1.2.2.tar.xz", "sha256": hashlib.sha256(tarball).hexdigest(),
               "file": "libsndfile-1.2.2.tar.xz"},
              {"url": f"{served}/LICENSE", "sha256": hashlib.sha256(text).hexdigest(),
               "file": "licences/libpng-LICENSE"}]
    sources.bundled_sources(wanted, tmp_path / "sources", tmp_path / "listing", tmp_path / "cache")
    assert (tmp_path / "sources" / "libsndfile-1.2.2.tar.xz").read_bytes() == tarball
    assert (tmp_path / "sources" / "licences" / "libpng-LICENSE").read_bytes() == text
    assert json.loads((tmp_path / "listing" / "fetched.json").read_text()) == sorted(wanted, key=lambda w: w["file"])
    # a rerun takes them from the cache: the server no longer has them
    _Files.files = {}
    sources.bundled_sources(wanted, tmp_path / "rerun", tmp_path / "rerun-listing", tmp_path / "cache")
    assert (tmp_path / "rerun" / "libsndfile-1.2.2.tar.xz").read_bytes() == tarball
    assert ((tmp_path / "rerun-listing" / "fetched.json").read_bytes()
            == (tmp_path / "listing" / "fetched.json").read_bytes())
    _Files.files["/libsndfile-1.2.2.tar.xz"] = b"other bytes"
    with pytest.raises(SystemExit, match="other bytes than its digest names"):
        sources.bundled_sources(wanted[:1], tmp_path / "again", tmp_path / "again-listing", tmp_path / "empty")
    assert not (tmp_path / "again" / "libsndfile-1.2.2.tar.xz").exists()
    assert not (tmp_path / "again-listing").exists()
    assert not list((tmp_path / "empty").rglob("*"))


def test_a_body_the_server_closes_short_of_its_length_is_a_failed_request_and_asked_again(tmp_path, served, clock,
                                                                                         capsys):
    """http.client reads a connection closed early as a plain end: the
    length the answer claimed is what tells it from other bytes."""
    tarball = b"the source of libsndfile"
    _Files.files = {"/libsndfile-1.2.2.tar.xz": [(tarball[:10], len(tarball)), tarball]}
    wanted = [{"url": f"{served}/libsndfile-1.2.2.tar.xz", "sha256": hashlib.sha256(tarball).hexdigest(),
               "file": "libsndfile-1.2.2.tar.xz"}]
    sources.bundled_sources(wanted, tmp_path / "sources", tmp_path / "listing", tmp_path / "cache")
    assert (tmp_path / "sources" / "libsndfile-1.2.2.tar.xz").read_bytes() == tarball
    assert clock.slept == [5]
    assert "libsndfile-1.2.2.tar.xz: 127.0.0.1:" in capsys.readouterr().out


def test_a_digest_that_is_no_sha256_is_never_a_path_into_the_cache(tmp_path, web, cache):
    answers, files, librarian = _superseded("dbus")
    listing = f"{PUBLICATIONS}/2?ws.op=sourceFileUrls&include_meta=true"
    named = json.loads(answers[listing])
    named[0]["sha256"] = "../../outside"
    answers[listing] = json.dumps(named).encode()
    fake = web(answers)
    with pytest.raises(SystemExit, match=r"dbus_1.0-1ubuntu1.dsc: '../../outside' is no SHA-256"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert not [url for url in fake.asked if "+sourcefiles" in url]


# -- a superseded Ubuntu source package: Launchpad's librarian, else Ubuntu's snapshot ----------

ORIG, DEBIAN = b"the upstream tarball", b"the packaging"
DSC = ("Format: 3.0 (quilt)\nSource: {source}\nChecksums-Sha256:\n"
       f" {hashlib.sha256(ORIG).hexdigest()} {len(ORIG)} {{source}}_{{upstream}}.orig.tar.gz\n"
       f" {hashlib.sha256(DEBIAN).hexdigest()} {len(DEBIAN)} {{source}}_{{version}}.debian.tar.xz\n")
PUBLICATIONS = "https://api.launchpad.net/1.0/ubuntu/+archive/primary/+sourcepub"


class _Clock:
    """The script's clock, with no waiting: a sleep moves it on and is
    kept; a request that times out costs HTTP_TIMEOUT_S of it."""

    def __init__(self):
        self.now, self.slept = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class _Body(io.BytesIO):
    """An answer's body, with what http.client's response says is left of
    the length it was answered with."""

    @property
    def length(self):
        return len(self.getvalue()) - self.tell()


class _Web:
    """The services as urllib meets them, with no network: each URL answers
    with its bytes, an HTTP status, an exception or a function making a
    response; a list is one answer per asking. Every URL asked is kept, in
    order."""

    def __init__(self, answers, clock):
        self.answers, self.asked, self.clock = answers, [], clock

    def __call__(self, request, timeout=None):
        url = request if isinstance(request, str) else request.full_url
        self.asked.append(url)
        answer = self.answers.get(url, 404)
        if isinstance(answer, list):
            answer = answer.pop(0)
        if callable(answer):
            answer = answer()
        if isinstance(answer, TimeoutError):
            self.clock.now += timeout
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, {404: "Not Found", 502: "Bad Gateway",
                                                       503: "Service Unavailable"}.get(answer, ""), {}, None)
        return _Body(answer) if isinstance(answer, bytes) else answer


class _CutShort(_Body):
    """An answer whose body stops after its first bytes: the socket's
    timeout mid-read, after the file was opened and written to."""

    def read(self, size=-1):
        if self.tell():
            raise TimeoutError("The read operation timed out")
        return super().read(4)


def _superseded(source, component="main", version="1.0-1ubuntu1"):
    """A source package Launchpad published twice (security, then updates)
    and superseded in both: its answers, and the files of its version —
    named in the librarian's URLs as Launchpad quotes them."""
    upstream = version.rsplit("-", 1)[0]
    files = {f"{source}_{version}.dsc": DSC.format(source=source, upstream=upstream, version=version).encode(),
             f"{source}_{upstream}.orig.tar.gz": ORIG, f"{source}_{version}.debian.tar.xz": DEBIAN}
    librarian = (f"https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/{source}/"
                 + urllib.parse.quote(version))
    entries = [{"self_link": f"{PUBLICATIONS}/1", "component_name": component, "pocket": "Security",
                "date_published": "2022-10-27T13:08:16.550783+00:00",
                "date_made_pending": "2026-12-07T12:59:37.913029+00:00"},
               {"self_link": f"{PUBLICATIONS}/2", "component_name": component, "pocket": "Updates",
                "date_published": "2022-10-27T14:29:09.794790+00:00",
                "date_made_pending": "2026-12-07T16:01:35.100165+00:00"},
               {"self_link": f"{PUBLICATIONS}/3", "component_name": component, "pocket": "Proposed",
                "date_published": None, "date_made_pending": None}]
    query = (f"https://api.launchpad.net/1.0/ubuntu/+archive/primary?ws.op=getPublishedSources&source_name={source}"
             f"&{urllib.parse.urlencode({'version': version})}&exact_match=true")
    listing = [{"url": f"{librarian}/{urllib.parse.quote(name)}", "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest()} for name, body in files.items()]
    answers = {query: json.dumps({"entries": entries}).encode(),
               f"{PUBLICATIONS}/2?ws.op=sourceFileUrls&include_meta=true": json.dumps(listing).encode(),
               **{f"{librarian}/{urllib.parse.quote(name)}": body for name, body in files.items()}}
    return answers, files, librarian


SNAPSHOT_DBUS = "https://snapshot.ubuntu.com/ubuntu/20261207T160135Z/pool/main/d/dbus"
LIBRARIAN_ORIG = "https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/dbus/1.0-1ubuntu1/dbus_1.0.orig.tar.gz"


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(sources, "time", fake)
    return fake


@pytest.fixture
def cache(tmp_path_factory):
    return tmp_path_factory.mktemp("cache")


@pytest.fixture
def web(monkeypatch, clock):
    def install(answers):
        fake = _Web(answers, clock)
        monkeypatch.setattr(sources.urllib.request, "urlopen", fake)
        return fake
    return install


def _held(cache):
    """What the cache holds: its entries, by digest."""
    return {p.name: p.read_bytes() for p in cache.rglob("*") if p.is_file() and not p.name.endswith(".url")}


def _named(cache):
    """The URL each entry of the cache first came from, by digest."""
    return {p.name.removesuffix(".url"): p.read_text() for p in cache.rglob("*.url")}


def test_a_superseded_version_comes_from_launchpads_librarian(tmp_path, web, cache, clock):
    answers, files, librarian = _superseded("dbus")
    fake = web(answers)
    came_from, cached = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert came_from == {name: f"{librarian}/{name}" for name in files}
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == files
    assert not [url for url in fake.asked if "snapshot" in url]
    assert clock.slept == [] and cached == []
    assert _held(cache) == {hashlib.sha256(body).hexdigest(): body for body in files.values()}
    assert _named(cache) == {hashlib.sha256(body).hexdigest(): f"{librarian}/{name}" for name, body in files.items()}


def test_what_the_librarian_fails_to_serve_comes_from_the_snapshot_at_the_last_moment_it_was_published(
        tmp_path, web, cache):
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = TimeoutError("timed out")
    answers[f"{librarian}/dbus_1.0-1ubuntu1.debian.tar.xz"] = 503
    answers[f"{librarian}/dbus_1.0-1ubuntu1.dsc"] = urllib.error.URLError(ConnectionRefusedError("refused"))
    answers.update({f"{SNAPSHOT_DBUS}/{name}": body for name, body in files.items()})
    web(answers)
    came_from, cached = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    # the updates pocket's record, superseded last: its moment, its component
    assert came_from == {name: f"{SNAPSHOT_DBUS}/{name}" for name in files}
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == files


def test_a_rerun_takes_every_file_it_holds_from_the_cache_and_asks_the_web_for_none(tmp_path, web, cache):
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = 503
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = ORIG
    web(answers)
    (tmp_path / "first").mkdir()
    first, _ = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path / "first", cache)
    # the next run: the librarian and the snapshot down, Launchpad's record still read
    answers, _, _ = _superseded("dbus")
    for name in files:
        answers[f"{librarian}/{name}"] = 503
        answers[f"{SNAPSHOT_DBUS}/{name}"] = 503
    fake = web(answers)
    (tmp_path / "rerun").mkdir()
    came_from, cached = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path / "rerun", cache)
    # each named by the URL it first came from, the snapshot's for the one the librarian failed
    assert came_from == first and first["dbus_1.0.orig.tar.gz"] == f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"
    assert cached == sorted(files)
    assert all(url.startswith("https://api.launchpad.net/") for url in fake.asked)
    # the same bytes as a fresh fetch, file for file
    assert ({p.name: p.read_bytes() for p in (tmp_path / "rerun").iterdir()}
            == {p.name: p.read_bytes() for p in (tmp_path / "first").iterdir()} == files)


def test_a_cache_entry_that_holds_other_bytes_is_fetched_again(tmp_path, web, cache, capsys):
    answers, files, librarian = _superseded("dbus")
    web(answers)
    (tmp_path / "first").mkdir()
    sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path / "first", cache)
    entry = cache / "sha256" / hashlib.sha256(ORIG).hexdigest()
    entry.write_bytes(b"the upstream tarbalL")
    fake = web(_superseded("dbus")[0])
    (tmp_path / "rerun").mkdir()
    came_from, cached = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path / "rerun", cache)
    assert came_from == {name: f"{librarian}/{name}" for name in files}
    assert cached == sorted(name for name in files if name != "dbus_1.0.orig.tar.gz")
    assert [url for url in fake.asked if "+sourcefiles" in url] == [LIBRARIAN_ORIG]
    assert (tmp_path / "rerun" / "dbus_1.0.orig.tar.gz").read_bytes() == ORIG
    assert entry.read_bytes() == ORIG
    assert "dbus_1.0.orig.tar.gz: the cache holds other bytes than its digest names" in capsys.readouterr().out


class _Watched(_Body):
    """An answer that, while it is read, finds the cache holding nothing of
    it: what is mid-fetch is never an entry."""

    def __init__(self, body, cache):
        super().__init__(body)
        self.cache = cache

    def read(self, size=-1):
        digest = hashlib.sha256(ORIG).hexdigest()
        assert not [p for p in self.cache.rglob("*") if p.name.startswith(".") or p.name.startswith(digest)]
        return super().read(size)


def test_the_cache_is_written_only_with_bytes_checked_whole(tmp_path, web, cache):
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = 503
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = [b"other bytes", _CutShort(ORIG)]
    web(answers)
    with pytest.raises(SystemExit, match="other bytes than its digest names"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert hashlib.sha256(ORIG).hexdigest() not in _held(cache)
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = lambda: _CutShort(ORIG)
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = lambda: _CutShort(ORIG)
    (tmp_path / "cut").mkdir()
    web(answers)
    with pytest.raises(SystemExit, match="neither"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path / "cut", cache)
    assert hashlib.sha256(ORIG).hexdigest() not in _held(cache)
    assert not [p for p in cache.rglob("*") if p.name.startswith(".")]      # no partial left beside the entries
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = _Watched(ORIG, cache)
    web(answers)
    (tmp_path / "whole").mkdir()
    sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path / "whole", cache)
    assert _held(cache)[hashlib.sha256(ORIG).hexdigest()] == ORIG


def test_the_librarian_and_the_snapshot_are_asked_in_turn_with_waits_between_rounds(tmp_path, web, cache, clock,
                                                                                   capsys):
    answers, files, librarian = _superseded("dbus")
    answers[LIBRARIAN_ORIG] = [502, TimeoutError("The read operation timed out"), 502]
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = [503, 503, ORIG]
    fake = web(answers)
    came_from, cached = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert came_from["dbus_1.0.orig.tar.gz"] == f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"
    assert [url for url in fake.asked if url.endswith("orig.tar.gz")] == [
        LIBRARIAN_ORIG, f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] * 3
    assert clock.slept == [5, 15]
    said = [line for line in capsys.readouterr().out.splitlines() if "orig.tar.gz" in line]
    assert said == [
        "dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: Launchpad's librarian failed (HTTP 502 Bad Gateway), "
        "attempt 1 of at most 8; Ubuntu's snapshot next",
        "dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: Ubuntu's snapshot failed (HTTP 503 Service Unavailable), "
        "attempt 2 of at most 8; Launchpad's librarian next, in 5 s",
        "dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: Launchpad's librarian failed (The read operation timed out), "
        "attempt 3 of at most 8; Ubuntu's snapshot next",
        "dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: Ubuntu's snapshot failed (HTTP 503 Service Unavailable), "
        "attempt 4 of at most 8; Launchpad's librarian next, in 15 s",
        "dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: Launchpad's librarian failed (HTTP 502 Bad Gateway), "
        "attempt 5 of at most 8; Ubuntu's snapshot next",
        "dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: Ubuntu's snapshot served it, attempt 6"]


def test_a_file_neither_serves_on_the_whole_schedule_stops_the_step_naming_both(tmp_path, web, cache, clock):
    answers, files, librarian = _superseded("dbus")
    answers[LIBRARIAN_ORIG] = 502
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = 503
    fake = web(answers)
    with pytest.raises(SystemExit) as stopped:
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert str(stopped.value) == (
        f"dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: neither Launchpad's librarian ({LIBRARIAN_ORIG}: HTTP 502 Bad "
        f"Gateway) nor Ubuntu's snapshot ({SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz: HTTP 503 Service Unavailable) "
        "served it, 8 attempts over 65 s")
    assert [url for url in fake.asked if url.endswith("orig.tar.gz")] == [
        LIBRARIAN_ORIG, f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] * 4
    assert clock.slept == [5, 15, 45]
    assert not (tmp_path / "dbus_1.0.orig.tar.gz").exists()


def test_the_patience_with_a_file_is_bounded(tmp_path, web, cache, clock, capsys):
    """Each attempt timing out costs HTTP_TIMEOUT_S: the third round ends
    past the patience less the last wait, so no fourth starts."""
    answers, files, librarian = _superseded("dbus")
    answers[LIBRARIAN_ORIG] = TimeoutError("The read operation timed out")
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = TimeoutError("The read operation timed out")
    fake = web(answers)
    with pytest.raises(SystemExit, match=r"served it, 6 attempts over 200 s$"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert len([url for url in fake.asked if url.endswith("orig.tar.gz")]) == 6
    assert clock.slept == [5, 15]
    said = [line for line in capsys.readouterr().out.splitlines() if "orig.tar.gz" in line]
    assert said[-1].endswith("Ubuntu's snapshot failed (The read operation timed out), attempt 6 of at most 8; "
                             "giving up")


def test_a_file_the_snapshot_does_not_hold_leaves_the_librarian_alone_in_the_rounds(tmp_path, web, cache, clock,
                                                                                     capsys):
    answers, files, librarian = _superseded("dbus")
    answers[LIBRARIAN_ORIG] = [503, 503, ORIG]
    fake = web(answers)
    came_from, cached = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert came_from["dbus_1.0.orig.tar.gz"] == LIBRARIAN_ORIG
    assert [url for url in fake.asked if url.endswith("orig.tar.gz")] == [
        LIBRARIAN_ORIG, f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz", LIBRARIAN_ORIG, LIBRARIAN_ORIG]
    assert clock.slept == [5, 15]
    assert ("dbus 1.0-1ubuntu1: dbus_1.0.orig.tar.gz: Ubuntu's snapshot answered (HTTP 404 Not Found), asked no "
            "more, attempt 2 of at most 8; Launchpad's librarian next, in 5 s") in capsys.readouterr().out


def test_a_file_the_snapshot_does_not_hold_and_the_librarian_never_serves_stops_the_step_naming_both(
        tmp_path, web, cache, clock):
    answers, files, librarian = _superseded("dbus")
    answers[LIBRARIAN_ORIG] = 503
    fake = web(answers)
    with pytest.raises(SystemExit, match=r"neither Launchpad's librarian \(.*: HTTP 503 Service Unavailable\) nor "
                                         r"Ubuntu's snapshot \(.*: HTTP 404 Not Found\) served it, 5 attempts "
                                         r"over 65 s$"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert fake.asked.count(f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz") == 1
    assert fake.asked.count(LIBRARIAN_ORIG) == 4
    assert clock.slept == [5, 15, 45]


def test_other_bytes_from_the_snapshot_stop_the_step(tmp_path, web, cache):
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = 503
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = b"other bytes"
    fake = web(answers)
    with pytest.raises(SystemExit, match="other bytes than its digest names"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert not (tmp_path / "dbus_1.0.orig.tar.gz").exists()
    assert fake.asked.count(LIBRARIAN_ORIG) == 1


def test_a_dsc_from_the_snapshot_is_held_to_launchpads_digest(tmp_path, web, cache):
    """The .dsc is what the other files are checked against: it is checked
    itself, against the digest Launchpad's record states."""
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0-1ubuntu1.dsc"] = 503
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0-1ubuntu1.dsc"] = (
        DSC.format(source="dbus", upstream="1.0", version="1.0-1ubuntu1").encode() + b"Extra: 1\n")
    web(answers)
    with pytest.raises(SystemExit, match="dbus_1.0-1ubuntu1.dsc: other bytes than its digest names"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)


def test_a_body_cut_short_comes_whole_from_the_snapshot(tmp_path, web, cache):
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = _CutShort(ORIG)
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = ORIG
    web(answers)
    came_from, cached = sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert came_from["dbus_1.0.orig.tar.gz"] == f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"
    assert (tmp_path / "dbus_1.0.orig.tar.gz").read_bytes() == ORIG


def test_a_body_cut_short_by_both_leaves_no_file(tmp_path, web, cache):
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = lambda: _CutShort(ORIG)
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = lambda: _CutShort(ORIG)
    web(answers)
    with pytest.raises(SystemExit, match=r"neither Launchpad's librarian \(.*: The read operation timed out\) nor "
                                         r"Ubuntu's snapshot \(.*: The read operation timed out\)"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert not (tmp_path / "dbus_1.0.orig.tar.gz").exists()


def test_a_local_failure_is_no_reason_to_ask_the_snapshot(tmp_path, web, cache, monkeypatch):
    """A file that cannot be written fails as itself, never as the services."""
    answers, files, librarian = _superseded("dbus")
    fake = web(answers)
    monkeypatch.setattr(sources, "open", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")),
                        raising=False)
    with pytest.raises(OSError, match="No space left on device"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert not [url for url in fake.asked if "snapshot" in url]


def test_a_debian_versions_file_names_are_kept_and_quoted_for_the_snapshot(tmp_path, web, cache):
    version = "6.2.1+dfsg-3ubuntu1~22.04.1"
    answers, files, librarian = _superseded("gmp", version=version)
    assert "%2Bdfsg" in librarian and "~22.04.1" in librarian       # Launchpad's own quoting
    for name in files:
        answers[f"{librarian}/{urllib.parse.quote(name)}"] = 503
    snapshot = "https://snapshot.ubuntu.com/ubuntu/20261207T160135Z/pool/main/g/gmp"
    answers.update({f"{snapshot}/{urllib.parse.quote(name)}": body for name, body in files.items()})
    web(answers)
    came_from, cached = sources.from_launchpad("gmp", version, tmp_path, cache)
    assert came_from[f"gmp_{version}.dsc"] == f"{snapshot}/gmp_6.2.1%2Bdfsg-3ubuntu1~22.04.1.dsc"
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(files)
    assert "gmp_6.2.1+dfsg.orig.tar.gz" in files


def test_a_file_the_librarian_says_is_not_there_stops_the_step_without_the_snapshot(tmp_path, web, cache, clock):
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = [503, 404]
    fake = web(answers)
    with pytest.raises(SystemExit, match="dbus_1.0.orig.tar.gz: neither Launchpad's librarian .*HTTP 404"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    answers, files, librarian = _superseded("dbus")
    answers[f"{librarian}/dbus_1.0.orig.tar.gz"] = 404
    fake = web(answers)
    with pytest.raises(SystemExit, match="dbus_1.0.orig.tar.gz: Launchpad's librarian answered HTTP 404"):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert not [url for url in fake.asked if "snapshot" in url]
    assert fake.asked.count(LIBRARIAN_ORIG) == 1


def test_launchpads_api_is_asked_on_the_same_schedule(tmp_path, web, cache, clock, capsys):
    answers, files, librarian = _superseded("dbus")
    listing = f"{PUBLICATIONS}/2?ws.op=sourceFileUrls&include_meta=true"
    answers[listing] = [502, TimeoutError("The read operation timed out"), answers[listing]]
    fake = web(answers)
    sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert fake.asked.count(listing) == 3
    assert clock.slept == [5, 15]
    assert (f"{listing}: api.launchpad.net failed (HTTP 502 Bad Gateway), attempt 1 of at most 4; "
            "api.launchpad.net next, in 5 s") in capsys.readouterr().out


def test_launchpads_api_gives_up_loudly_and_a_4xx_stops_it_at_once(tmp_path, web, cache, clock):
    answers, files, librarian = _superseded("dbus")
    listing = f"{PUBLICATIONS}/2?ws.op=sourceFileUrls&include_meta=true"
    answers[listing] = 502
    web(answers)
    with pytest.raises(SystemExit, match=re.escape(f"{listing}: api.launchpad.net ({listing}: HTTP 502 Bad Gateway) "
                                                   "did not serve it, 4 attempts over 65 s")):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    answers[listing] = 404
    clock.slept.clear()
    fake = web(answers)
    with pytest.raises(SystemExit, match=re.escape(f"{listing}: api.launchpad.net answered HTTP 404 Not Found")):
        sources.from_launchpad("dbus", "1.0-1ubuntu1", tmp_path, cache)
    assert fake.asked.count(listing) == 1 and clock.slept == []


def test_the_sources_list_names_a_cached_file_by_the_url_it_first_came_from(tmp_path, web, cache, monkeypatch):
    answers, files, librarian = _superseded("dbus")
    answers[LIBRARIAN_ORIG] = 503
    answers[f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"] = ORIG
    web(answers)
    monkeypatch.setattr(sources, "enable_sources", lambda apt: None)
    monkeypatch.setattr(sources.subprocess, "run", lambda command, **kw: type(
        "Done", (), {"returncode": 100 if command[1] == "source" else 0, "stderr": "E: Can not find version"})())
    wanted = [{"source": "dbus", "source_version": "1.0-1ubuntu1"}]
    sources.ubuntu_sources(wanted, tmp_path / "apt", tmp_path / "first", cache)
    first = json.loads((tmp_path / "first" / "fetched.json").read_text())
    assert first == [{"source": "dbus", "version": "1.0-1ubuntu1", "from": "launchpad",
                      "urls": {**{name: f"{librarian}/{name}" for name in files},
                               "dbus_1.0.orig.tar.gz": f"{SNAPSHOT_DBUS}/dbus_1.0.orig.tar.gz"},
                      "files": sorted(files)}]
    web(_superseded("dbus")[0])
    sources.ubuntu_sources(wanted, tmp_path / "apt", tmp_path / "rerun", cache)
    rerun = json.loads((tmp_path / "rerun" / "fetched.json").read_text())
    assert rerun == [{**first[0], "cached": sorted(files)}]
    assert sorted(p.name for p in (tmp_path / "rerun" / "dbus_1.0-1ubuntu1").iterdir()) == sorted(files)


def test_a_lib_packages_snapshot_is_under_its_four_letter_prefix(tmp_path, web, cache):
    answers, files, librarian = _superseded("libxml2")
    answers[f"{librarian}/libxml2_1.0.orig.tar.gz"] = 503
    snapshot = "https://snapshot.ubuntu.com/ubuntu/20261207T160135Z/pool/main/libx/libxml2"
    answers[f"{snapshot}/libxml2_1.0.orig.tar.gz"] = ORIG
    web(answers)
    came_from, cached = sources.from_launchpad("libxml2", "1.0-1ubuntu1", tmp_path, cache)
    assert came_from["libxml2_1.0.orig.tar.gz"] == f"{snapshot}/libxml2_1.0.orig.tar.gz"


@pytest.mark.parametrize("source, component, path", [
    ("dbus", "main", "pool/main/d/dbus"),
    ("libxml2", "main", "pool/main/libx/libxml2"),
    ("lib3ds", "universe", "pool/universe/lib3/lib3ds"),
    ("glibc", "main", "pool/main/g/glibc"),
])
def test_the_pool_path_is_the_archives(source, component, path):
    assert sources.pool_path(source, component) == path


def test_a_record_still_published_is_in_the_snapshot_of_now():
    assert sources.published_until({"date_made_pending": None}).tzinfo is not None
    assert (sources.published_until({"date_made_pending": "2026-12-07T16:01:35.100165+00:00"})
            .strftime("%Y%m%dT%H%M%SZ") == "20261207T160135Z")
