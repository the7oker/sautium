"""
Local audio device enumeration.

sounddevice is an optional dependency at runtime: inside the Docker image
(Linux, no PortAudio shared library / no audio stack) the import fails and
`list_devices()` returns [] — the "local" output type then simply doesn't
appear in /api/player/outputs. No special-casing anywhere else.

ASIO note: the Windows wheels ship two PortAudio DLLs; the ASIO-enabled
one loads only when SD_ENABLE_ASIO is set BEFORE the first import — the
launcher writes it into the backend .env (config_manager.generate_env_file).
"""

import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)

try:
    import sounddevice as sd
except Exception as e:  # missing wheel or missing PortAudio/audio stack
    sd = None
    logger.info("sounddevice unavailable — local output disabled (%s)", e)

# Host APIs we surface. MME / DirectSound / WDM-KS expose the same physical
# endpoints WASAPI already covers, only through older, higher-latency APIs —
# listing them would triple every device with worse duplicates.
_HOSTAPIS = ("Windows WASAPI", "ASIO", "Core Audio")

# PortAudio is not thread-safe across Pa_Terminate/Pa_Initialize: a rescan
# racing a concurrent enumeration or stream open/close from another uvicorn
# or player-loop thread dies with an access violation inside the DLL (the
# ASIO build especially — observed as a silent backend APPCRASH). EVERY
# PortAudio call in this process goes through pa_lock; engine.py takes it
# around stream open/start/stop/abort/close too.
pa_lock = threading.RLock()

# Open-stream census: reinit with a live stream invalidates it natively (no
# Python exception, just a dangling handle) — rescan() refuses while any
# stream exists, whatever backend owns it.
_open_streams = 0

# PortAudio's device list may be out of date: a card ended under its stream, or
# did not open (device_lost). The next look for a device reads the hardware anew.
_stale = False


def stream_opened() -> None:
    global _open_streams
    with pa_lock:
        _open_streams += 1


def stream_closed() -> None:
    global _open_streams
    with pa_lock:
        _open_streams -= 1


def device_lost() -> None:
    """A card ended under its stream, or did not open: the list still names
    it, at an index that opens nothing even once it is back."""
    global _stale
    with pa_lock:
        _stale = True


def available() -> bool:
    return sd is not None


def label(device_id: Optional[str]) -> str:
    """What the UI calls the device `device_id` names (list_devices): its
    name, or the system's default output where none is named."""
    return (device_id or "").partition("::")[2] or "System default output"


def list_devices() -> list[dict]:
    """Output devices across the supported host APIs. `device_id` is
    "{hostapi}::{name}" — PortAudio indices shift between restarts and
    hotplugs, names within a host API don't."""
    if sd is None:
        return []
    devices = []
    try:
        with pa_lock:
            hostapis = sd.query_hostapis()
            for dev_index, dev in enumerate(sd.query_devices()):
                if dev["max_output_channels"] < 1:
                    continue
                api = hostapis[dev["hostapi"]]
                if api["name"] not in _HOSTAPIS:
                    continue
                devices.append({
                    "device_id": f"{api['name']}::{dev['name']}",
                    "name": dev["name"],
                    "hostapi": api["name"],
                    "channels": dev["max_output_channels"],
                    "default_samplerate": dev["default_samplerate"],
                    "is_default": dev_index == api["default_output_device"],
                })
    except Exception as e:
        logger.error("device enumeration failed: %s", e)
        return []
    return devices


def _reinit_survives_elsewhere() -> bool:
    """Run the same terminate+initialize in a process we can afford to lose.

    A reinit unloads and reloads every registered ASIO driver, and those are
    third-party native code with our address space in their hands. A vendor
    driver whose USB device is unplugged is a common way to get an access
    violation out of one, and an access violation cannot be caught — no
    `except`, no lock, no amount of serialisation saves the process. Observed
    twice on this host: pressing Rescan killed the backend outright, with WER
    naming libportaudio64bit-asio.dll.

    So the dangerous half runs in a child first. If the child dies, the same
    call would most likely have killed us, and the honest response is to skip
    the rescan and say why — a stale device list is a far smaller failure than
    a backend that vanishes when someone opens a settings screen."""
    import subprocess
    import sys
    probe = ("import sounddevice as sd; sd._terminate(); sd._initialize(); "
             "sd.query_hostapis(); sd.query_devices(); print('ok')")
    try:
        out = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("PortAudio reinit probe could not run (%s)", e)
        return False
    if out.returncode == 0 and "ok" in out.stdout:
        return True
    logger.error(
        "PortAudio reinit crashes this machine's audio drivers (probe exit %s) "
        "— skipping device rescan. A driver for an unplugged ASIO device is "
        "the usual cause; the existing device list stays in use.",
        out.returncode)
    return False


def rescan() -> None:
    """Re-enumerate hardware. PortAudio snapshots the device list at library
    init — a DAC plugged in AFTER the backend started is invisible until a
    terminate+initialize cycle (hotplug is not tracked). Refuses while any
    stream is open: reinit would invalidate it natively."""
    global _stale
    if sd is None:
        return
    with pa_lock:
        if _open_streams > 0:
            logger.warning("device rescan skipped: %d stream(s) open",
                           _open_streams)
            return
        # As fresh as it gets here, a refused reinit's list included: asked
        # again at the next card that does not open, never at every track
        _stale = False
        if not _reinit_survives_elsewhere():
            return
        try:
            sd._terminate()
            sd._initialize()
            logger.info("PortAudio reinitialized (device rescan)")
        except Exception as e:
            logger.error("PortAudio reinit failed: %s", e)


def resolve_device(device_id: Optional[str]) -> int:
    """PortAudio device index for a stored device_id, resolved at stream-open
    time and good only under the pa_lock it was read in: a rescan numbers the
    devices anew. None picks the default WASAPI/CoreAudio output. A device
    the list does not name, or a list known out of date (device_lost), has
    the hardware looked at again: a DAC switched on since is found by its name
    and host API. Raises LookupError when it is not there — never another
    device in its place."""
    if sd is None:
        raise LookupError("sounddevice unavailable")
    with pa_lock:
        idx = None if _stale else _listed(device_id)
        if idx is None:
            rescan()
            idx = _listed(device_id)
        if idx is None:
            raise LookupError("no default output device" if device_id is None
                              else f"output device not found: {device_id}")
        return idx


def present(device_id: Optional[str]) -> bool:
    """Is the device there to be opened, as far as the system lists it?"""
    try:
        resolve_device(device_id)
    except LookupError:
        return False
    return True


def _listed(device_id: Optional[str]) -> Optional[int]:
    if device_id is None:
        for d in list_devices():
            if d["is_default"] and d["hostapi"] != "ASIO":
                return _index_of(d["hostapi"], d["name"])
        return None
    hostapi, _, name = device_id.partition("::")
    return _index_of(hostapi, name)


def _index_of(hostapi: str, name: str) -> Optional[int]:
    hostapis = sd.query_hostapis()
    for dev_index, dev in enumerate(sd.query_devices()):
        if (dev["max_output_channels"] >= 1
                and hostapis[dev["hostapi"]]["name"] == hostapi
                and dev["name"] == name):
            return dev_index
    return None
