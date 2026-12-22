"""Microsoft's C++ runtime beside the Windows programs Sautium runs that
import it (app-local deployment): PostgreSQL's, the backend's interpreter's
and the launcher's own.

A clean Windows has none of it. EDB's installer, Visual Studio and countless
applications install Microsoft's Visual C++ Redistributable system-wide, so a
developer's machine never shows the gap (Windows Sandbox did: initdb stopped
on "VCRUNTIME140.dll was not found", 2026-12-21, WIN-VCRT-1), and EDB's
binaries zip, python.org's embeddable Python and the wheels carry part of it
or none. Each folder gets the DLLs its programs import and do not carry,
whether or not the machine has the redistributable: one path, whatever the
machine holds. Read from the PE import tables of every binary (2026-12-21):

- PostgreSQL (EDB's 18.7 zip): vcruntime140 in every program; initdb and
  postgres load ICU 77, which imports msvcp140 and vcruntime140_1. pgvector's
  vector.dll carries its runtime (linked statically);
- the backend's interpreter: python.org's zip carries vcruntime140 and
  vcruntime140_1; mojimoji (cutlet's), torch, torchaudio, torchvision,
  ctranslate2 and numba import msvcp140, torch_python msvcp140_atomic_wait;
- the launcher's runtime (python-build-standalone, which carries
  vcruntime140 and vcruntime140_1): libtorrent imports msvcp140.

The backend's interpreter gets the whole set, over python.org's own two
(CRASH-BGE-1, 2026-12-22). Microsoft's rule for binaries of several toolsets
is that the runtime be "at least as new as the latest build tools used by any
app component", and python.org's 3.12.9 carries 14.42 where over a hundred
of the wheels' files that import vcruntime140 were linked by 14.44 to 14.52
(read off their PE headers: pandas, scikit-learn, cryptography,
pydantic_core). No failure is known from it.

The launcher's runtime has the same gap and keeps it (2026-12-22): its
vcruntime140 is 14.44, and 19 files of its packages (aiohttp, cryptography,
multidict) were linked by 14.51. Only the launcher places files there, and it
runs on that very DLL: Windows lets a loaded one be renamed, never replaced,
and between two renames there is none — a power cut there would leave a
launcher that cannot start, and the launcher repairs everything else. A newer
runtime at the installer's build would close it (desktop/build_common.py;
python-build-standalone's 20261215 still carries 14.44).

ffmpeg, fpcalc, deno, Node and MinGit import none of it (the UCRT, a part of
Windows 10, or the system's msvcrt). Windows looks for a DLL in the folder of
the program that loads it before anywhere else, and Python's extension
modules and ctypes look there too (LoadLibraryExW with
LOAD_LIBRARY_SEARCH_DEFAULT_DIRS, which includes the application directory):
how every wheel's extension finds the vcruntime140 beside python.exe.

The source is Microsoft's own redistributable, at the version
downloads.ARTIFACTS pins. Its terms let a person install and use copies of
it, and forbid sharing or distributing them: Sautium carries none, and each
node fetches the package from Microsoft and takes the DLLs out of it. The
package is never run (running it asks for an administrator, and Sautium's
install never does): it is a WiX Burn bundle whose payloads lie in MSZIP
cabinets, which zlib reads. The DLLs are kept unpacked beside the tree
(<project root>/vc-redist, with the digest they came from), so a folder the
installer laid again is given them back with no download.
"""

import http.client
import logging
import os
import struct
import sys
import threading
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional

from desktop.downloads import ARTIFACTS, Refused, fetch

logger = logging.getLogger(__name__)

ARTIFACT = "vc-redist"

# What each folder's programs import of the runtime and do not carry, or
# carry older than its packages need (the interpreter's vcruntime140 pair)
POSTGRESQL = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")
INTERPRETER = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_atomic_wait.dll")
LAUNCHER = ("msvcp140.dll", "msvcp140_atomic_wait.dll")     # never what it runs on
_ALL = tuple(sorted(set(POSTGRESQL + INTERPRETER + LAUNCHER)))

DOWNLOADING = "Downloading Microsoft's C++ runtime…"

# The x64 runtime's MSI cabinet, by its path in the bundle's manifest; its
# files are named by their MSI keys, `<dll>_amd64`
_MINIMUM_CAB = "packages\\vcRuntimeMinimum_amd64\\cab1.cab"
_KEY_SUFFIX = "_amd64"
_BURN = "{http://schemas.microsoft.com/wix/2008/Burn}"
_BURN_MAGIC = 0x00F14300
_BURN_CABINETS = 1

_lock = threading.Lock()


class Unavailable(RuntimeError):
    """The pinned package could not be had (offline, refused, a server's
    error): its reason."""


def place(folder: Path, names: Iterable[str], progress_cb: Optional[Callable] = None) -> None:
    """`names` in `folder`, each the pinned package's copy, written whole (a
    .part renamed into place). A copy with the package's bytes is kept; one
    of another pin is replaced, or kept while a process holds it (Windows
    refuses the rename) until a later start. Raises Unavailable, or OSError
    for the disk, when a name is not in `folder` and the package's copy
    cannot be had; with every name there the folder runs on what it has,
    said in the log."""
    names = tuple(names)
    with _lock:
        try:
            source = _unpacked(progress_cb)
        except (Unavailable, OSError) as e:
            if all((folder / name).is_file() for name in names):
                logger.warning("%s runs on the copies of Microsoft's C++ runtime it holds: %s", folder, e)
                return
            raise
        for name in names:
            body = (source / name).read_bytes()
            target = folder / name
            if target.is_file() and target.read_bytes() == body:
                continue
            try:
                _write(target, body)
            except OSError as e:
                if not target.is_file():
                    raise
                logger.warning("%s stays until a later start: %s", target, e)
                continue
            logger.info("%s placed in %s", name, folder)


def launcher_runtime() -> Optional[Path]:
    """The folder of the interpreter this launcher runs on, where it is
    Sautium's own (the Windows installer's runtime, stamped by the build):
    None elsewhere. A Python someone runs a checkout with is theirs."""
    if sys.platform != "win32":
        return None
    from desktop.build_common import RUNTIME_STAMP
    folder = Path(sys.executable).parent
    return folder if (folder / RUNTIME_STAMP).is_file() else None


def _cache() -> Path:
    from desktop.utils import get_project_root
    return get_project_root() / ARTIFACT


def _unpacked(progress_cb: Optional[Callable]) -> Path:
    """The folder of the pinned package's DLLs: kept while its stamp is the
    pin's, otherwise fetched, unpacked and stamped last."""
    folder = _cache()
    stamp = folder / ".pinned"
    pin = ARTIFACTS[ARTIFACT].sha256
    if (stamp.is_file() and stamp.read_text(encoding="ascii") == pin
            and all((folder / name).is_file() for name in _ALL)):
        return folder
    if progress_cb:
        progress_cb(DOWNLOADING)
    package = folder.with_name(f"_{ARTIFACT}_download.exe")
    try:
        try:
            fetch(ARTIFACT, package)
        except (OSError, http.client.HTTPException, Refused) as e:
            raise Unavailable(f"Microsoft's C++ runtime: {e}") from e
        dlls = unpack(package.read_bytes(), _ALL)
    finally:
        try:
            package.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("%s stays: %s", package, e)
    folder.mkdir(exist_ok=True)
    stamp.unlink(missing_ok=True)
    for name, body in dlls.items():
        _write(folder / name, body)
    stamp.write_text(pin, encoding="ascii")
    logger.info("Microsoft's C++ runtime unpacked from %s", ARTIFACTS[ARTIFACT].url)
    return folder


def _write(path: Path, body: bytes) -> None:
    part = path.with_name(path.name + ".part")
    try:
        part.write_bytes(body)
        os.replace(part, path)
    except OSError:
        part.unlink(missing_ok=True)
        raise


def unpack(package: bytes, names: Iterable[str]) -> Dict[str, bytes]:
    """{name: bytes} of the DLLs `names` in the redistributable `package`:
    its Burn manifest names the attached payload that is the x64 runtime's
    cabinet, and that cabinet holds each DLL under its MSI key. ValueError
    for a package of another shape."""
    stub, engine_end, sizes = _burn_header(package)
    manifest = ET.fromstring(_cabinet(package, stub)["0"])
    payload = next((p for p in manifest.iter(_BURN + "Payload") if p.get("FilePath") == _MINIMUM_CAB), None)
    if payload is None:
        raise ValueError(f"the package's manifest names no {_MINIMUM_CAB}")
    container = next((c for c in manifest.iter(_BURN + "Container") if c.get("Id") == payload.get("Container")),
                     None)
    if container is None or container.get("AttachedIndex") is None:
        raise ValueError(f"{_MINIMUM_CAB} is in no attached container of the package")
    index = int(container.get("AttachedIndex"))
    # The attached containers follow the engine (the stub, the UX container
    # and the bundle's original signature) in their order
    offset = engine_end + sum(sizes[1:index])
    cab = _cabinet(package, offset).get(payload.get("SourcePath"))
    if cab is None:
        raise ValueError(f"the package's container holds no {payload.get('SourcePath')}")
    inner = _cabinet(cab, 0)
    found = {}
    for name in names:
        body = inner.get(name + _KEY_SUFFIX)
        if body is None:
            raise ValueError(f"{name} is not in the package's x64 runtime")
        found[name] = body
    return found


def _burn_header(exe: bytes) -> tuple:
    """(the UX container's offset, where the attached containers begin, the
    containers' sizes) from the bundle's .wixburn section."""
    if exe[:2] != b"MZ":
        raise ValueError("not a Windows program")
    pe = struct.unpack_from("<I", exe, 0x3C)[0]
    if exe[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not a Windows program")
    sections, optional = struct.unpack_from("<H", exe, pe + 6)[0], struct.unpack_from("<H", exe, pe + 20)[0]
    table = pe + 24 + optional
    for i in range(sections):
        entry = table + 40 * i
        if exe[entry:entry + 8].rstrip(b"\0") == b".wixburn":
            at = struct.unpack_from("<I", exe, entry + 20)[0]
            break
    else:
        raise ValueError("not a Burn bundle: no .wixburn section")
    magic = struct.unpack_from("<I", exe, at)[0]
    stub, sig_offset, sig_size, fmt, count = struct.unpack_from("<I4xIIII", exe, at + 24)
    if magic != _BURN_MAGIC or fmt != _BURN_CABINETS:
        raise ValueError(f"not a Burn bundle of cabinets (magic {magic:#x}, format {fmt})")
    sizes = struct.unpack_from(f"<{count}I", exe, at + 48)
    engine_end = sig_offset + sig_size if sig_offset else stub + sizes[0]
    return stub, engine_end, sizes


def _cabinet(data: bytes, offset: int) -> Dict[str, bytes]:
    """{name: bytes} of the cabinet at `offset` of `data`: one cabinet of a
    set, its folders stored or MSZIP (each block a deflate stream whose
    window is the 32 KB the blocks before it produced)."""
    if data[offset:offset + 4] != b"MSCF":
        raise ValueError(f"no cabinet at {offset}")
    files_at = struct.unpack_from("<I", data, offset + 16)[0]
    folders, files, flags = struct.unpack_from("<HHH", data, offset + 26)
    if flags & 0x3:
        raise ValueError("a cabinet that spans a set")
    at = offset + 36
    folder_reserve = data_reserve = 0
    if flags & 0x4:
        header_reserve, folder_reserve, data_reserve = struct.unpack_from("<HBB", data, at)
        at += 4 + header_reserve
    streams = []
    for _ in range(folders):
        start, blocks, compression = struct.unpack_from("<IHH", data, at)
        at += 8 + folder_reserve
        streams.append(_folder(data, offset + start, blocks, compression & 0xF, data_reserve))
    out = {}
    at = offset + files_at
    for _ in range(files):
        size, start, folder = struct.unpack_from("<IIH", data, at)
        end = data.index(b"\0", at + 16)
        out[data[at + 16:end].decode("utf-8")] = streams[folder][start:start + size]
        at = end + 1
    return out


def _folder(data: bytes, at: int, blocks: int, compression: int, reserve: int) -> bytes:
    if compression not in (0, 1):
        raise ValueError(f"a cabinet folder of compression {compression}")
    out = bytearray()
    for _ in range(blocks):
        size, unpacked = struct.unpack_from("<HH", data, at + 4)
        at += 8 + reserve
        block = data[at:at + size]
        at += size
        if compression == 0:
            out += block
            continue
        if block[:2] != b"CK":
            raise ValueError("an MSZIP block without its signature")
        inflate = zlib.decompressobj(-15, zdict=bytes(out[-32768:])) if out else zlib.decompressobj(-15)
        chunk = inflate.decompress(block[2:]) + inflate.flush()
        if len(chunk) != unpacked:
            raise ValueError("an MSZIP block of another size than its header says")
        out += chunk
    return bytes(out)
