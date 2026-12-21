"""Microsoft's Visual C++ redistributable as desktop/vc_runtime reads it,
made in the test: a Windows program whose .wixburn section names the UX
container (a cabinet whose file "0" is the Burn manifest), the engine's
original signature, then the attached container, a cabinet that holds the
payloads by their ids (`a4`), one of them the x64 runtime's MSI cabinet with
the DLLs under their MSI keys (`msvcp140.dll_amd64`). The cabinets are
MSZIP, a deflate stream per 32 KB block whose window is the blocks before
it in its folder, as Microsoft's are, and the attached one carries the
reserve fields a signed cabinet has; the layout is the one read off VC_redist.x64.exe
14.44 and 14.52 on 2026-12-21 (WIN-VCRT-1)."""

import hashlib
import struct
import zlib
from pathlib import Path

from desktop import downloads, vc_runtime

BURN_NS = "http://schemas.microsoft.com/wix/2008/Burn"
MINIMUM_CAB = "packages\\vcRuntimeMinimum_amd64\\cab1.cab"


def dlls(seed: str = "14.52") -> dict:
    """The four DLLs, each its own bytes, long enough to span MSZIP blocks
    with text a later block takes from an earlier one's window."""
    return {name: (b"MZ" + f"{name} {seed} ".encode() * 3000)
            for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_atomic_wait.dll")}


def _folder(stream: bytes, compressed: bool, data_reserve: int) -> list:
    """A folder's CFDATA blocks: MSZIP, each block's window the 32 KB the
    folder's blocks before it produced, or stored."""
    blocks, window = [], b""
    for at in range(0, len(stream), 32768):
        chunk = stream[at:at + 32768]
        if compressed:
            deflate = (zlib.compressobj(9, zlib.DEFLATED, -15, zdict=window[-32768:]) if window
                       else zlib.compressobj(9, zlib.DEFLATED, -15))
            body = b"CK" + deflate.compress(chunk) + deflate.flush()
        else:
            body = chunk
        window += chunk
        blocks.append(struct.pack("<IHH", 0, len(body), len(chunk)) + b"\xee" * data_reserve + body)
    return blocks


def cabinet(files: dict, compressed: bool = True, reserve: tuple = None, folder_each: bool = False) -> bytes:
    """A cabinet holding `files` ({name: bytes}) in order: in one folder, or
    each in a folder of its own; `reserve` the (header, folder, data)
    reserve sizes, as a signed cabinet carries."""
    header_reserve, folder_reserve, data_reserve = reserve or (0, 0, 0)
    groups = [[name] for name in files] if folder_each else [list(files)]
    folders, entries = [], b""
    for index, names in enumerate(groups):
        offset = 0
        for name in names:
            entries += struct.pack("<IIHHHH", len(files[name]), offset, index, 0, 0, 0x20) + name.encode() + b"\0"
            offset += len(files[name])
        folders.append(_folder(b"".join(files[n] for n in names), compressed, data_reserve))
    head = 36 + (4 + header_reserve if reserve else 0)
    files_at = head + len(groups) * (8 + folder_reserve)
    at = files_at + len(entries)
    table = b""
    for blocks in folders:
        table += struct.pack("<IHH", at, len(blocks), 1 if compressed else 0) + b"\xdd" * folder_reserve
        at += sum(len(b) for b in blocks)
    out = struct.pack("<4sIIIIIBBHHHHH", b"MSCF", 0, at, 0, files_at, 0, 3, 1, len(groups), len(files),
                      0x4 if reserve else 0, 0, 0)
    if reserve:
        out += struct.pack("<HBB", header_reserve, folder_reserve, data_reserve) + b"\xcc" * header_reserve
    return out + table + entries + b"".join(b"".join(blocks) for blocks in folders)


def redistributable(runtime: dict = None, source: str = "a4", signed: bool = True,
                    minimum: str = MINIMUM_CAB, attached_index: int = 1) -> bytes:
    """The package: its manifest names the x64 runtime's cabinet (at the
    path `minimum`) as the attached payload `source`, beside another
    package's, in the attached container `attached_index` (the ones before
    it hold something else)."""
    runtime = dlls() if runtime is None else runtime
    inner = cabinet({name + "_amd64": body for name, body in runtime.items()}, folder_each=True)
    other = cabinet({"vcruntime140_threads.dll_amd64": b"MZ another package"})
    before = [cabinet({"a0": b"an earlier container's payload"}) for _ in range(attached_index - 1)]
    manifest = (f'<?xml version="1.0" encoding="utf-8"?><BurnManifest xmlns="{BURN_NS}">'
                '<UX><Payload Id="thm.xml" FilePath="thm.xml" SourcePath="u0" /></UX>'
                + "".join(f'<Container Id="Earlier{i}" FilePath="VC_redist.x64.exe" AttachedIndex="{i + 1}" '
                          'Attached="yes" />' for i in range(attached_index - 1)) +
                f'<Container Id="WixAttachedContainer" FilePath="VC_redist.x64.exe" AttachedIndex="{attached_index}" '
                'Attached="yes" Primary="yes" />'
                '<Payload Id="cabAdditional" FilePath="packages\\vcRuntimeAdditional_amd64\\cab1.cab" '
                'Packaging="embedded" SourcePath="a1" Container="WixAttachedContainer" />'
                f'<Payload Id="cabMinimum" FilePath="{minimum}" Packaging="embedded" '
                f'SourcePath="{source}" Container="WixAttachedContainer" />'
                '</BurnManifest>').encode()
    ux = cabinet({"0": manifest, "u0": b"<Theme/>"})
    attached = cabinet({"a1": other, source: inner}, reserve=(20, 4, 8), folder_each=True)
    containers = before + [attached]
    signature = b"\x30\x82 the engine's own signature" if signed else b""

    # MZ, the PE header with one section, .wixburn, padded to the stub's size
    pe = 0x40
    optional = 240
    table = pe + 24 + optional
    burn_at = table + 40
    stub = burn_at + 48 + 4 * (1 + len(containers)) + 64
    sig_at = stub + len(ux) if signed else 0
    head = bytearray(stub)
    head[:2] = b"MZ"
    struct.pack_into("<I", head, 0x3C, pe)
    head[pe:pe + 4] = b"PE\0\0"
    struct.pack_into("<HHIIIHH", head, pe + 4, 0x8664, 1, 0, 0, 0, optional, 0x22)
    struct.pack_into("<H", head, pe + 24, 0x20B)
    struct.pack_into("<8sIIIIIIHHI", head, table, b".wixburn", 64, 0x1000, 64, burn_at, 0, 0, 0, 0, 0x40000040)
    struct.pack_into("<II16sIIIIII", head, burn_at, 0x00F14300, 2, b"\x11" * 16, stub, 0, sig_at, len(signature),
                     1, 1 + len(containers))
    struct.pack_into(f"<{1 + len(containers)}I", head, burn_at + 48, len(ux), *map(len, containers))
    return bytes(head) + ux + signature + b"".join(containers)


def pin(monkeypatch, tmp_path: Path, runtime: dict = None, source: str = "a4") -> downloads.Artifact:
    """The package served as a file:// artifact, pinned as vc_runtime's."""
    package = tmp_path / f"VC_redist-{source}.x64.exe"
    package.write_bytes(redistributable(runtime, source))
    artifact = downloads.Artifact(package.as_uri(), hashlib.sha256(package.read_bytes()).hexdigest())
    monkeypatch.setitem(downloads.ARTIFACTS, vc_runtime.ARTIFACT, artifact)
    return artifact


def unreachable(monkeypatch, tmp_path: Path) -> None:
    """A pin no node can have: its file is gone."""
    monkeypatch.setitem(downloads.ARTIFACTS, vc_runtime.ARTIFACT,
                        downloads.Artifact((tmp_path / "gone.exe").as_uri(), "2" * 64))
