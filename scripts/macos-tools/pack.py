"""A folder as a tar archive whose bytes depend on its files alone: entries in
name order, one time, owner root, modes 755 or 644 by the execute bit,
symlinks as they are. `.tar.xz` is compressed (xz -9e), `.tar` is not (the
sources asset: its tarballs are compressed already). The same folder packs
to the same tar on any machine, and to the same .tar.xz with the same
liblzma — what lets anyone check an asset against its build
(scripts/macos-tools/build.sh).

    python3 pack.py <folder> <archive.tar.xz | archive.tar>
"""

import hashlib
import io
import lzma
import os
import stat
import sys
import tarfile

MTIME = 1767225600          # 2026-01-01 00:00 UTC


def entry(root: str, rel: str) -> tuple:
    path = os.path.join(root, rel)
    st = os.lstat(path)
    info = tarfile.TarInfo(rel)
    info.mtime = MTIME
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    if stat.S_ISLNK(st.st_mode):
        info.type = tarfile.SYMTYPE
        info.linkname = os.readlink(path)
        info.mode = 0o777
        return info, None
    if stat.S_ISDIR(st.st_mode):
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        return info, None
    if not stat.S_ISREG(st.st_mode):
        raise SystemExit(f"{rel}: neither a file, a folder nor a link")
    info.size = st.st_size
    info.mode = 0o755 if st.st_mode & 0o111 else 0o644
    return info, path


def names(root: str) -> list:
    found = []
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(dirs + files):
            found.append(os.path.relpath(os.path.join(folder, name), root))
    return sorted(found)


def pack(root: str, out: str) -> str:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for rel in names(root):
            info, path = entry(root, rel)
            if path is None:
                tar.addfile(info)
            else:
                with open(path, "rb") as f:
                    tar.addfile(info, f)
    data = raw.getvalue()
    if out.endswith(".tar.xz"):
        data = lzma.compress(data, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64,
                             preset=9 | lzma.PRESET_EXTREME)
    elif not out.endswith(".tar"):
        raise SystemExit("the archive is a .tar.xz or a .tar")
    with open(out, "xb") as f:
        f.write(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    folder, archive = sys.argv[1:3]
    print(f"{pack(folder, archive)}  {os.path.basename(archive)}  {os.path.getsize(archive)}")
