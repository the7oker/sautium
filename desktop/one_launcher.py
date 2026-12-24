"""One launcher a data folder. A second one — another click on the shortcut
while the first is starting, in the tray, in its set-up or quitting; a run
from a terminal beside the app; `open -n`; a checkout beside the installed
one — brings the first one's window forward and ends. Two of them ran one
database, and each took the other's backend for an orphan and stopped it.

Another account of the machine has a data folder of its own: its launcher is
another node's, never this one.

The lock is the operating system's, on `launcher.lock` in the data folder: a
launcher that died holds nothing, and nothing it started holds it either (the
file is not inherited). The two meet through the system as well — a named
event on Windows, a FIFO beside the lock elsewhere — which the first opens
before it asks for the lock, so whoever is refused the lock is heard, and a
word said before the first one listens waits for it.

Both bootstraps (desktop/windows, desktop/macos) hold the same lock while they
set the tree up, from their payload's copy of this file: the names here are a
contract between releases. Stdlib only, for them."""

import hashlib
import os
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

LOCK_NAME = "launcher.lock"
FIFO_NAME = "launcher.show"

ALREADY_RUNNING = "Sautium is already running."


class _Event:
    """Windows: an auto-reset event of the session, named by the data folder."""

    def __init__(self, data_dir: Path):
        import ctypes
        from ctypes import wintypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32.AllowSetForegroundWindow.argtypes = (wintypes.DWORD,)
        kernel32.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = (wintypes.HANDLE,)
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        folder = os.path.normcase(os.path.realpath(data_dir))
        name = "Local\\SautiumShow-" + hashlib.sha256(folder.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        self._handle = kernel32.CreateEventW(None, False, False, name)
        error = ctypes.get_last_error()
        if not self._handle:
            raise ctypes.WinError(error)
        self.met = error == 183         # ERROR_ALREADY_EXISTS: somebody else holds it

    @classmethod
    def ask(cls, data_dir: Path) -> bool:
        try:
            event = cls(data_dir)
        except PermissionError:         # an elevated launcher's: it hears no one below it
            return False
        try:
            if event.met:
                # Windows lets only the process a click started raise a
                # window: this one, which hands the leave on (ASFW_ANY)
                event._user32.AllowSetForegroundWindow(0xFFFFFFFF)
                event.wake()
            return event.met
        finally:
            event.close()

    def wake(self) -> None:
        self._kernel32.SetEvent(self._handle)

    def wait(self) -> None:
        self._kernel32.WaitForSingleObject(self._handle, 0xFFFFFFFF)    # INFINITE

    def close(self) -> None:
        self._kernel32.CloseHandle(self._handle)


class _Fifo:
    """Elsewhere: a FIFO in the data folder, held open both ways — it has a
    reader for as long as its launcher holds it, and never an end of file."""

    def __init__(self, data_dir: Path):
        path = data_dir / FIFO_NAME
        try:
            os.mkfifo(path, 0o600)
        except FileExistsError:
            pass
        self._fd = os.open(path, os.O_RDWR)

    @classmethod
    def ask(cls, data_dir: Path) -> bool:
        try:
            fd = os.open(data_dir / FIFO_NAME, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:                 # no reader (ENXIO): the first one ended meanwhile
            return False
        try:
            os.write(fd, b"s")
        finally:
            os.close(fd)
        return True

    def wake(self) -> None:
        os.write(self._fd, b"w")

    def wait(self) -> None:
        os.read(self._fd, 1)

    def close(self) -> None:
        os.close(self._fd)


_Meeting = _Event if sys.platform == "win32" else _Fifo


def _locked(path: Path) -> Optional[int]:
    """The open lock, or None where another launcher holds it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):      # EWOULDBLOCK; EACCES on Windows
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


class OneLauncher:
    """This process's hold on its data folder. `take` it before anything that
    counts on being alone; `let_go` before a successor is started, and before
    the window that could be shown goes."""

    def __init__(self, data_dir: Path):
        self._data_dir = data_dir
        self._lock: Optional[int] = None
        self._meeting = None
        self._listener: Optional[threading.Thread] = None
        self._letting_go = False

    def take(self) -> bool:
        """Whether this is the data folder's one launcher now."""
        if self._lock is not None:
            return True
        try:
            meeting = _Meeting(self._data_dir)
        except PermissionError:
            if sys.platform != "win32":
                raise
            return False                # an elevated launcher holds the event
        self._lock = _locked(self._data_dir / LOCK_NAME)
        if self._lock is None:
            meeting.close()
            return False
        self._meeting = meeting
        return True

    def show_the_first(self) -> None:
        """Refused the folder: the launcher that holds it shows its window.
        One that cannot be reached from here — it runs elevated, or in another
        session of this account — leaves the click a word, not nothing."""
        if not _Meeting.ask(self._data_dir):
            _say(ALREADY_RUNNING)

    def watch(self, on_show: Callable[[], None]) -> None:
        """`on_show` for each launcher that asks, on a thread of its own: it
        hands the word to the window's thread and returns. A hold that was
        not let go of has its listener still."""
        if self._listener is not None:
            return
        self._letting_go = False

        def listen():
            while True:
                self._meeting.wait()
                if self._letting_go:
                    return
                on_show()

        self._listener = threading.Thread(target=listen, name="one-launcher", daemon=True)
        self._listener.start()

    def let_go(self) -> None:
        """The next launcher is free to start, and a word said from here on is
        its."""
        if self._lock is None:
            return
        if self._listener is not None:
            self._letting_go = True
            self._meeting.wake()
            self._listener.join()
            self._listener = None
        lock, self._lock = self._lock, None
        if sys.platform == "win32":
            # A closed file's lock goes when Windows gets to it: the
            # successor asks at once
            import msvcrt
            msvcrt.locking(lock, msvcrt.LK_UNLCK, 1)
        os.close(lock)
        self._meeting.close()
        self._meeting = None


def _say(words: str) -> None:
    if sys.platform == "win32":
        import ctypes
        # MB_ICONINFORMATION | MB_SETFOREGROUND
        ctypes.windll.user32.MessageBoxW(None, words, "Sautium", 0x40 | 0x10000)
    elif sys.stderr is not None:
        print(words, file=sys.stderr)
