"""What a power cut leaves on an NTFS disk (POWER-CUT-1): names, sizes and
renames are in the journal and stand; the bytes of a file nothing put on the
disk are not there, and it comes back at its right length, full of zeros. A
file small enough to lie in its own record goes with the journal."""

import base64
import hashlib
import os
import zipfile
from pathlib import Path

try:
    import fcntl
except ImportError:         # Windows
    fcntl = None

IN_ITS_RECORD = 600


class PowerCut(BaseException):
    """The light goes out: no handler of the product's runs after it."""


class Disk:
    """What was put on the disk, by the calls that do it, and a cut."""

    def __init__(self, monkeypatch):
        self.flushed = {}
        self.dies_at = None         # the name a rename gives, as which the light goes out
        monkeypatch.setattr(os, "fsync", self._flush)
        if hasattr(fcntl, "F_FULLFSYNC"):
            asked = fcntl.fcntl
            monkeypatch.setattr(fcntl, "fcntl", lambda fd, cmd, *arg: (
                self._flush(fd) if cmd == fcntl.F_FULLFSYNC else asked(fd, cmd, *arg)))
        for name in ("replace", "rename"):
            monkeypatch.setattr(os, name, self._renaming(getattr(os, name)))

    def _flush(self, fd) -> None:
        st = os.fstat(fd)
        self.flushed[st.st_dev, st.st_ino] = (st.st_size, st.st_mtime_ns)

    def _renaming(self, rename):
        def renamed(src, dst, **how):
            rename(src, dst, **how)
            if self.dies_at is not None and Path(dst).name == self.dies_at:
                raise PowerCut(dst)
        return renamed

    def unwritten(self, root: Path) -> list:
        """The files under `root` a cut now would leave as zeros."""
        found = []
        for path in Path(root).rglob("*"):
            st = path.lstat()
            if path.is_file() and not path.is_symlink() and st.st_size > IN_ITS_RECORD \
                    and self.flushed.get((st.st_dev, st.st_ino)) != (st.st_size, st.st_mtime_ns):
                found.append(path)
        return sorted(found)

    def comes_back(self, root: Path) -> None:
        """The light is on again."""
        self.dies_at = None
        for path in self.unwritten(root):
            zeros(path)


def zeros(path: Path, tail: int = None) -> None:
    """`path` as a cut leaves it: its length, and zeros — its last `tail`
    bytes, or all of it."""
    size = path.stat().st_size
    with open(path, "r+b") as f:
        f.seek(size - (tail or size))
        f.write(bytes(tail or size))


def wheel(folder: Path, name: str, version: str, files: dict) -> Path:
    """A wheel pip installs, made of `files` ({its path: its text})."""
    path = folder / f"{name}-{version}-py3-none-any.whl"
    info = f"{name}-{version}.dist-info"
    files = dict(files)
    files[f"{info}/METADATA"] = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    files[f"{info}/WHEEL"] = "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    record = []
    with zipfile.ZipFile(path, "w") as zf:
        for rel, text in files.items():
            data = text.encode()
            zf.writestr(rel, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record.append(f"{rel},sha256={digest},{len(data)}")
        record.append(f"{info}/RECORD,,")
        zf.writestr(f"{info}/RECORD", "\n".join(record) + "\n")
    return path
