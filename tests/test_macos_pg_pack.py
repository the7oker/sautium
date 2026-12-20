"""The macOS PostgreSQL asset's pack (scripts/macos-pg/pack.py, MAC-PG-1).

On a synthetic EDB zip whose Mach-Os are made here, universal and signed the
way the linker signs (a CodeDirectory of SHA-256 page hashes): the pack keeps
what a node runs and the libraries those load, thins each Mach-O to one
architecture by its slice, and gives the same bytes for the same inputs. A
Mach-O a node could not run stops it: a newer macOS than the launcher's, a
library outside @rpath and the system's, an rpath that is no relative one, an
arm64 slice with no signature or with pages its signature does not match."""

import hashlib
import importlib.util
import io
import json
import struct
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("macos_pg_pack", REPO / "scripts" / "macos-pg" / "pack.py")
pack = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pack)

ARM64, X86_64 = pack.ARCHES["arm64"], pack.ARCHES["x86_64"]
PAGE = 4096


def _lc_str(cmd: int, head: bytes, text: str) -> bytes:
    """A load command carrying a string after its fixed fields, padded to 8."""
    body = text.encode() + b"\0"
    size = 8 + len(head) + len(body)
    size += -size % 8
    return struct.pack("<II", cmd, size) + head + body.ljust(size - 8 - len(head), b"\0")


def macho(cputype: int, *, loads=("/usr/lib/libSystem.B.dylib",), rpaths=(), minos=(13, 0, 0),
          signed=True, body=b"code") -> bytes:
    """A thin 64-bit Mach-O: its load commands, `body` as its code, and
    (signed) a SuperBlob with one CodeDirectory over every page before it."""
    commands = [struct.pack("<IIIIII", pack.LC_BUILD_VERSION, 24, 1,
                            (minos[0] << 16) | (minos[1] << 8) | minos[2], 0, 0)]
    for lib in loads:
        commands.append(_lc_str(0xC, struct.pack("<IIII", 24, 2, 0x10000, 0x10000), lib))
    for rpath in rpaths:
        commands.append(_lc_str(pack.LC_RPATH, struct.pack("<I", 12), rpath))
    if signed:
        commands.append(b"")                        # the signature's command, placed below
    sizeofcmds = sum(len(c) for c in commands) + (16 if signed else 0)
    header = struct.pack("<IiiIIIII", pack.MH_MAGIC_64, cputype, 0, 6,
                         len(commands), sizeofcmds, 0, 0)
    code = body.ljust(PAGE + 100, b"\x90")          # two pages: the hash of each is checked
    if not signed:
        return header + b"".join(commands) + code
    head_len = len(header) + sizeofcmds
    code_limit = head_len + len(code)
    n_pages = -(-code_limit // PAGE)
    cd_head = 44 + 4 + 4 + 4 + 8                    # up to codeLimit64 (version 0x20300)
    ident = b"test\0"
    hash_offset = cd_head + len(ident)
    cd_len = hash_offset + 32 * n_pages
    blob_len = 12 + 8 + cd_len
    sig_cmd = struct.pack("<IIII", pack.LC_CODE_SIGNATURE, 16, code_limit, blob_len)
    unsigned = header + b"".join(commands[:-1]) + sig_cmd + code
    hashes = b"".join(hashlib.sha256(unsigned[i * PAGE:min((i + 1) * PAGE, code_limit)]).digest()
                      for i in range(n_pages))
    cd = struct.pack(">IIIIIIIIIBBBBIIIIQ", pack.CS_CODEDIRECTORY, cd_len, 0x20300, 0x20002,
                     hash_offset, cd_head, 0, n_pages, code_limit, 32, 2, 0, 12, 0, 0, 0, 0, 0)
    superblob = struct.pack(">III", pack.CS_SUPERBLOB, blob_len, 1) + struct.pack(">II", 0, 20)
    return unsigned + superblob + cd + ident + hashes


def fat(arm64: bytes, x86_64: bytes) -> bytes:
    """A universal binary of the two slices, each at a page boundary."""
    out = bytearray(struct.pack(">II", pack.FAT_MAGIC, 2))
    offset = PAGE
    slices = []
    for cputype, data in ((X86_64, x86_64), (ARM64, arm64)):
        out += struct.pack(">iiIII", cputype, 0, offset, len(data), 12)
        slices.append((offset, data))
        offset += len(data) + (-len(data) % PAGE)
    for at, data in slices:
        out += b"\0" * (at - len(out)) + data
    return bytes(out)


def universal(**kw) -> bytes:
    return fat(macho(ARM64, **kw), macho(X86_64, **kw))


def edb_zip(path: Path, links=(), **overrides) -> Path:
    """A zip shaped like EDB's macOS binaries: the binaries, the server's
    modules (a procedural language that links a framework outside the
    system's among them), the libraries, share, the notices, and the parts a
    node never runs."""
    exe = dict(rpaths=("@loader_path/../lib",))
    members = {f"pgsql/bin/{b}": universal(**exe) for b in pack.BINS}
    members["pgsql/bin/postgres"] = universal(loads=("@rpath/libicuuc.77.1.dylib", "/usr/lib/libSystem.B.dylib"),
                                              **exe)
    members["pgsql/bin/pgbench"] = universal(**exe)
    members["pgsql/lib/libicuuc.77.1.dylib"] = universal(loads=("@rpath/libicudata.77.dylib",),
                                                         rpaths=("@loader_path",))
    members["pgsql/lib/libicudata.77.dylib"] = universal()
    members["pgsql/lib/libicuuc.dylib"] = universal()            # a copy under another name: no one loads it
    members["pgsql/lib/postgresql/plpgsql.dylib"] = universal()
    members["pgsql/lib/postgresql/dblink.dylib"] = universal(loads=("@rpath/libpq.5.dylib",),
                                                              rpaths=("@loader_path/..",))
    members["pgsql/lib/libpq.5.dylib"] = universal(rpaths=("@loader_path",))
    members["pgsql/lib/postgresql/pltcl.dylib"] = universal(
        loads=("/Library/edb/languagepack/v6/Tcl-8.6/lib/libtcl8.6.dylib",))
    members["pgsql/lib/postgresql/hstore_plperl.dylib"] = universal(
        loads=("/Library/edb/languagepack/v6/Perl-5.38/lib/libperl.dylib",))
    members["pgsql/lib/postgresql/pgxs/src/Makefile.global"] = b"# pgxs"
    members["pgsql/share/postgresql/extension/plpgsql.control"] = b"default_version = '1.0'\n"
    members["pgsql/share/postgresql/timezone/UTC"] = b"TZif"
    members["pgsql/include/postgres.h"] = b"/* headers */"
    members["pgsql/pgAdmin 4.app/Contents/Info.plist"] = b"<plist/>"
    for name in pack.NOTICES:
        members[f"pgsql/{name}"] = f"the text of {name}".encode()
    members.update(overrides)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in sorted(members.items()):
            info = zipfile.ZipInfo(name, (2026, 11, 12, 11, 0, 0))
            info.external_attr = (0o100755 if name.startswith("pgsql/bin/") else 0o100644) << 16
            if name in links:                       # as `zip -y` stores one: the target's name as its bytes
                info.external_attr = 0o120777 << 16
            zf.writestr(info, data)
    return path


def pgvector_build(folder: Path, dylib: bytes = None) -> Path:
    """What build-pgvector.sh writes."""
    dylib = dylib if dylib is not None else fat(macho(ARM64), macho(X86_64, signed=False))
    (folder / "lib").mkdir(parents=True)
    (folder / "share" / "extension").mkdir(parents=True)
    (folder / "lib" / "vector.dylib").write_bytes(dylib)
    (folder / "share" / "extension" / "vector.control").write_text("default_version = '1.0.0'\n")
    (folder / "share" / "extension" / "vector--1.0.0.sql").write_text("-- install\n")
    (folder / "share" / "extension" / "vector--0.8.7--1.0.0.sql").write_text("-- update\n")
    (folder / "LICENSE").write_text("pgvector's licence\n")
    (folder / "BUILD.json").write_text(json.dumps({
        "source": pack.PGVECTOR, "built_with": {"compiler": "clang", "sdk": "27.3", "against": "EDB"},
        "dylib_sha256": hashlib.sha256(dylib).hexdigest()}))
    return folder


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    def make(links=(), **overrides):
        zip_path = edb_zip(tmp_path / "edb.zip", links, **overrides)
        monkeypatch.setitem(pack.EDB, "sha256", hashlib.sha256(zip_path.read_bytes()).hexdigest())
        folder = tmp_path / "pgvector"
        if not folder.exists():
            pgvector_build(folder)
        return zip_path, folder
    return make


def _members(blob: bytes) -> dict:
    import lzma
    with tarfile.open(fileobj=io.BytesIO(lzma.decompress(blob))) as tf:
        return {m.name: (m, tf.extractfile(m).read() if m.isfile() else None) for m in tf.getmembers()}


def test_the_pack_keeps_what_a_node_runs_thinned_and_gives_the_same_bytes_twice(inputs, tmp_path):
    zip_path, folder = inputs()
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "a"), "--release", "3"]) == 0
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "b"), "--release", "3"]) == 0
    for name in ("pg-macos-arm64.tar.xz", "pg-macos-x86_64.tar.xz", "macos_pg.json"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes(), name

    digest = json.loads((tmp_path / "a" / "macos_pg.json").read_text())
    assert digest["release"] == 3 and digest["postgresql"] == pack.EDB["version"]
    for arch, cputype in (("arm64", ARM64), ("x86_64", X86_64)):
        blob = (tmp_path / "a" / f"pg-macos-{arch}.tar.xz").read_bytes()
        asset = digest["assets"][arch]
        assert asset == {"url": f"https://github.com/the7oker/sautium/releases/download/macos-pg-3/"
                                f"pg-macos-{arch}.tar.xz",
                         "sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}
        members = _members(blob)
        files = {n for n, (m, _) in members.items() if m.isfile()}
        assert files == ({f"pgsql/bin/{b}" for b in pack.BINS} | {
            # loaded by postgres, by the library it loads, by a module
            "pgsql/lib/libicuuc.77.1.dylib", "pgsql/lib/libicudata.77.dylib", "pgsql/lib/libpq.5.dylib",
            "pgsql/lib/postgresql/plpgsql.dylib", "pgsql/lib/postgresql/dblink.dylib",
            "pgsql/lib/postgresql/vector.dylib",
            "pgsql/share/postgresql/extension/plpgsql.control", "pgsql/share/postgresql/timezone/UTC",
            "pgsql/share/postgresql/extension/vector.control",
            "pgsql/share/postgresql/extension/vector--1.0.0.sql",
            "pgsql/share/postgresql/extension/vector--0.8.7--1.0.0.sql",
            "pgsql/server_license.txt", "pgsql/commandlinetools_3rd_party_licenses.txt",
            "pgsql/pgvector_license.txt", "pgsql/MANIFEST.json"})
        # Every folder is an entry, and every entry is the same owner and time
        assert {n for n, (m, _) in members.items() if m.isdir()} >= {"pgsql", "pgsql/lib/postgresql"}
        assert {(m.uid, m.gid, m.uname, m.gname, m.mtime) for m, _ in members.values()} == {
            (0, 0, "", "", pack.MTIME)}
        assert members["pgsql/bin/postgres"][0].mode == 0o755
        assert members["pgsql/share/postgresql/timezone/UTC"][0].mode == 0o644
        # Thinned: each Mach-O is its slice of the universal one, byte for byte
        for name in files:
            data = members[name][1]
            if pack.is_macho(data):
                assert struct.unpack_from("<Ii", data) == (pack.MH_MAGIC_64, cputype), name
        source = zipfile.ZipFile(zip_path).read("pgsql/bin/postgres")
        assert members["pgsql/bin/postgres"][1] == pack.thin(source, arch, "postgres")
        manifest = json.loads(members["pgsql/MANIFEST.json"][1])
        assert manifest["arch"] == arch and manifest["postgresql"]["sha256"] == pack.EDB["sha256"]
        assert manifest["files"] == {n: hashlib.sha256(members[n][1]).hexdigest()
                                     for n in files - {"pgsql/MANIFEST.json"}}


@pytest.mark.parametrize("override, said", [
    ({"pgsql/lib/postgresql/plpgsql.dylib": universal(minos=(15, 0, 0))}, "needs macOS (15, 0, 0)"),
    ({"pgsql/lib/postgresql/plpgsql.dylib": universal(loads=("/opt/homebrew/lib/libintl.8.dylib",))},
     "loads /opt/homebrew/lib/libintl.8.dylib, outside @rpath"),
    ({"pgsql/lib/postgresql/plpgsql.dylib": universal(rpaths=("/Users/runner/work/lib",))},
     "looks for its libraries in /Users/runner/work/lib"),
    ({"pgsql/lib/postgresql/plpgsql.dylib": universal(signed=False)}, "arm64 slice is not signed"),
    ({"pgsql/lib/postgresql/plpgsql.dylib": universal(loads=("@rpath/libgone.dylib",),
                                                      rpaths=("@loader_path/..",))},
     "loads @rpath/libgone.dylib, which is in none of its rpaths"),
])
def test_a_macho_a_node_cannot_run_stops_the_pack(inputs, tmp_path, capsys, override, said):
    zip_path, folder = inputs(**override)
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "out"), "--release", "1"]) == 1
    assert said in capsys.readouterr().err
    assert not (tmp_path / "out" / "macos_pg.json").exists()


def test_a_link_in_the_zip_and_a_library_only_one_slice_loads_stop_the_pack(inputs, tmp_path, capsys):
    """zipfile reads a link as its target's name: carried, it would be a text
    file where a library is. And the closure is read off the arm64 slices, so
    each architecture's own slices are held to the tree it found."""
    zip_path, folder = inputs(links=("pgsql/lib/libicudata.77.dylib",),
                              **{"pgsql/lib/libicudata.77.dylib": b"libicudata.77.1.dylib"})
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "out"), "--release", "1"]) == 1
    assert "pgsql/lib/libicudata.77.dylib is a symbolic link in" in capsys.readouterr().err

    x86_only = fat(macho(ARM64), macho(X86_64, loads=("@rpath/libx86only.dylib",), rpaths=("@loader_path/..",)))
    zip_path, folder = inputs(**{"pgsql/lib/postgresql/plpgsql.dylib": x86_only,
                                 "pgsql/lib/libx86only.dylib": universal()})
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "out"), "--release", "1"]) == 1
    assert ("pgsql/lib/postgresql/plpgsql.dylib loads @rpath/libx86only.dylib, which is in none of its rpaths"
            in capsys.readouterr().err)
    assert not (tmp_path / "out" / "macos_pg.json").exists()


def test_a_slice_whose_pages_its_signature_does_not_match_stops_the_pack(inputs, tmp_path, capsys):
    good = macho(ARM64)
    at = good.index(b"code")
    broken = good[:at] + b"cod3" + good[at + 4:]
    zip_path, folder = inputs(**{"pgsql/lib/postgresql/plpgsql.dylib": fat(broken, macho(X86_64))})
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "out"), "--release", "1"]) == 1
    assert "plpgsql.dylib: page 0 does not match its code signature" in capsys.readouterr().err
    # The same check passes the slice as signed
    pack.check_signature(good, pack.read_macho(good, "good")["signature"], "good")


def test_the_pack_takes_only_its_pinned_inputs(inputs, tmp_path, capsys, monkeypatch):
    zip_path, folder = inputs()
    monkeypatch.setitem(pack.EDB, "sha256", "0" * 64)
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "out"), "--release", "1"]) == 1
    assert "is not EDB's 18.7-1 zip" in capsys.readouterr().err

    zip_path, folder = inputs()
    build = json.loads((folder / "BUILD.json").read_text())
    (folder / "BUILD.json").write_text(json.dumps({**build, "dylib_sha256": "0" * 64}))
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "out"), "--release", "1"]) == 1
    assert "vector.dylib is not the one its BUILD.json records" in capsys.readouterr().err
    (folder / "BUILD.json").write_text(json.dumps({**build, "source": {**pack.PGVECTOR, "version": "0.8.7"}}))
    assert pack.main([str(zip_path), str(folder), str(tmp_path / "out"), "--release", "1"]) == 1
    assert "is not a build of pgvector 1.0.0 from its pin" in capsys.readouterr().err


def test_the_build_and_the_pack_pin_the_same_sources():
    script = (REPO / "scripts" / "macos-pg" / "build-pgvector.sh").read_text(encoding="utf-8")
    assert f"EDB_SHA={pack.EDB['sha256']}\n" in script
    assert f"PGV_VERSION={pack.PGVECTOR['version']}\n" in script
    assert f"PGV_SHA={pack.PGVECTOR['sha256']}\n" in script
    assert pack.PGVECTOR["url"] == ("https://github.com/pgvector/pgvector/archive/refs/tags/"
                                    f"v{pack.PGVECTOR['version']}.tar.gz")
    # What the tree pins was packed from these
    from desktop.downloads import MACOS_PG
    assert MACOS_PG["postgresql"] == pack.EDB["version"]
    assert MACOS_PG["pgvector"] == pack.PGVECTOR["version"]
