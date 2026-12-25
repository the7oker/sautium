"""A folder's name as PostgreSQL's programs on Windows can take it: ASCII alone.

They are narrow programs: a path reaches them in the machine's code page. A
letter the page lacks comes as `?` and names nothing. One it has is no better:
initdb hands the server the path of its own share folder as text of an SQL
statement, the server reads UTF-8, and the byte of an "é" or a "Ж" ends it
(`invalid byte sequence for encoding "UTF8"`). The launcher keeps both the
programs and the data under the user's folder, so on Windows nobody whose name
is not plain Latin could set a node up (until 2026-12-26).

So such a path goes to them under another name of the same folder: the short
one NTFS keeps beside the long (`C:\\Users\\7D52~1`), else, on a volume that
keeps none, through a junction to Sautium's data folder. The junction lies in a
folder of its own in ProgramData that only this account may write — in one
that others may, any account of the computer could lead it elsewhere — and
the data folder remembers where (LINK).

Every path for one of those programs, its own first, passes `for_postgres`;
what a person is told keeps the folder's real name."""

import logging
import os
import secrets
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

LINK = "ascii-path"


class NoName(OSError):
    """The folder has no name PostgreSQL's programs can take."""


def for_postgres(path: Path) -> Path:
    """`path`, by its ASCII name where its own is not. Raises NoName."""
    if sys.platform != "win32" or str(path).isascii():
        return path
    short = _short(path)
    if str(short).isascii():
        return short
    from desktop.config_manager import get_data_dir
    data_dir = get_data_dir()
    try:
        inside = path.relative_to(data_dir)
        return _junction(data_dir) / inside
    except (OSError, ValueError) as e:
        raise NoName(f"PostgreSQL cannot work in {path}: {e}") from e


def _short(path: Path) -> Path:
    """The path with the short name NTFS keeps of each folder that is there;
    a folder with none keeps its own."""
    import ctypes
    here = path
    while not here.exists() and here != here.parent:
        here = here.parent
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    said = ctypes.create_unicode_buffer(32768)
    if not kernel32.GetShortPathNameW(str(here), said, len(said)):
        logger.warning("No short name of %s: %s", here, ctypes.WinError(ctypes.get_last_error()))
        return path
    return Path(said.value) / path.relative_to(here)


def _junction(target: Path) -> Path:
    """The junction to `target`: the one an earlier start made, else a new one."""
    record = target / LINK
    if record.exists():
        try:
            link = Path(record.read_text(encoding="utf-8").strip())
            if os.path.samefile(link, target):
                return link
            why = f"{link} leads elsewhere"
        except (OSError, ValueError) as e:      # gone; not this account's to read; a record a cut left as zeroes
            why = str(e)
        logger.warning("The junction to %s an earlier start made is of no use (%s): another is made", target, why)
    import _winapi
    # 0o700: this account and the administrators alone (CPython since 3.12.4)
    folder = Path(os.environ["PROGRAMDATA"]) / f"Sautium-{secrets.token_hex(8)}"
    folder.mkdir(mode=0o700)
    link = folder / "data"
    _winapi.CreateJunction(str(target), str(link))
    record.write_text(str(link), encoding="utf-8")
    logger.info("The disk keeps no short names: PostgreSQL's programs reach %s by %s", target, link)
    return link
