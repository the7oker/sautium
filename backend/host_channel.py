"""The node's side of the host agent (scripts/host_agent.py; PI-NODE-1 F2):
what the node may ask of the machine it runs on, and how the answer comes
back.

A request is the NAME of an empty file in the folder the agent watches — one
of VERBS, and nothing else: the agent reads no content, so there is no parser
of the node's words on the host's side. The node writes it there through a
bind of that folder alone (docker-compose.pi.yml); the agent empties the
folder by handles, never following what the node put in it.

The answer comes back through this node's own API, signed with the CHANNEL'S
key (`SAUTIUM_HOST_CHANNEL_KEY`, from the agent's own folder `./host/`, which
no container mounts) — never with `.api_secret`, which lives where the node
writes: the middleware admits that key on ANSWER_PATH alone
(auth_hmac.HMACAuthMiddleware). A node controlled by an attacker knows the
key too, and gains by it what it has already: it can tell its own page
anything.

The node knows from its environment whether the channel exists: no key, no
agent installed — a page then says the command to run on the machine
instead (PI-NODE-2B).

The diagnostics report is JSON by section (format 2, since 2026-11-21,
B-99): the machine's facts and the containers' logs apart by NAME, so a
support bundle takes the facts as structural (`system`) and the logs only in
a ticked `logs` — no line a container logged can move into the facts. An
answer wakes whoever waits for it on this process's loop (`expect`,
`answered`): the support worker asks and waits for the event, never polls.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

VERBS = ("check", "update", "diagnostics",
         "hqplayer", "hqplayer-start", "hqplayer-stop", "hqplayer-restart", "hqplayer-set", "power",
         "stop", "reboot", "poweroff")
# The machine restarted or turned off — logind's acts — and Sautium alone
# stopped for a person to power the machine by hand (PI-POWER-1): asked by
# their own routes (routers/host._machine_act), never by the bare name
POWER_VERBS = ("reboot", "poweroff")
MACHINE_ACTS = ("stop", *POWER_VERBS)
# The agent makes neither of POWER_VERBS within this many seconds of the
# machine's start (host_agent.POWER_FLOOR, a test holds them together), by
# the kernel's count: a container reads its host's /proc/uptime, so the
# page's countdown and the agent's refusal end at the same moment
POWER_FLOOR = 600
UPTIME = Path("/proc/uptime")
# HQPlayer on this machine (HQP-SERVICE-1): a look, the three acts on the one
# unit the HOST recorded, and its settings — asked by one name of their own a
# batch, `hqplayer-set.<key>.<value>[.<key>.<value>…]` (HQP_SETTINGS, HQP_START),
# never by the verb's bare name
HQP_VERBS = ("hqplayer", "hqplayer-start", "hqplayer-stop", "hqplayer-restart", "hqplayer-set")
_HQP_OUTCOMES = {"done", "refused", "floor", "failed"}
# What each verb's answer may say (the host_outcome ENUM, 001_initial.sql)
OUTCOMES = {
    "check": {"current", "offered", "rewrite", "refused", "floor", "failed"},
    "update": {"current", "updated", "undone", "refused", "floor", "failed"},
    "diagnostics": {"done", "floor", "failed"},
    # the supply's read (MORE-BUILD-1): a read, whatever it found
    "power": {"done", "failed"},
    # done: the node stops now and the machine's act follows; failed: past
    # the stop, the node started again
    **{verb: {"done", "refused", "floor", "failed"} for verb in POWER_VERBS},
    "stop": {"done", "refused", "failed"},
    **{verb: _HQP_OUTCOMES for verb in HQP_VERBS},
}
# An update's stages the agent tells as the update enters each, while the node
# still runs (UPDATE-STAGES-1, B-412; the host_update_stage ENUM, and
# scripts/host_agent.STAGES — a test holds them together)
UPDATE_STAGES = ("verify", "download", "build", "stop")
# The settings of HQPlayer's the agent writes to its files: the one list the
# HQPlayer screen's "HQPlayer's own settings" draws (each row: the key, the
# label HQPlayer's Settings dialog gives it, and its values with their
# words — on/off alone is a switch), and the names the node may ask
# (scripts/host_agent.HQP_SETTINGS holds the same keys and values: a test
# holds the two together). The Output row is a card of the host's, by its
# id: `<id>-<device number>`.
_ONOFF = (("on", "On"), ("off", "Off"))
HQP_ROWS = (
    {"key": "auto-family", "label": "Adaptive rate",
     "values": (("off", "Off — the rate set"), ("grayed", "Default or lower"),
                ("on", "A multiple of the source's"))},
    {"key": "dac-bits", "label": "DAC bits",
     "values": (("0", "Default"), *((str(b), str(b)) for b in range(8, 33)))},
    {"key": "dsd-48k", "label": "48k DSD", "values": _ONOFF},
    {"key": "sdm-pack", "label": "SDM pack", "values": (("none", "None"), ("dop", "DoP"))},
    {"key": "buffer-time", "label": "Hardware buffer time",
     "values": (("0", "Default"), *((ms, f"{ms} ms") for ms in ("1", "2", "5", "10", "20", "50", "100", "250")))},
    {"key": "short-buffer", "label": "Short buffer",
     "values": (("off", "Off — the full buffer"), ("grayed", "Half"), ("on", "Minimal")),
     "hint": "Half makes volume changes respond sooner; Minimal is for video or live sound. A shorter buffer can "
             "cause dropouts — Off is best for music."},
    {"key": "quick-pause", "label": "Quick pause", "values": _ONOFF},
    {"key": "dsd-6db", "label": "DSD sources: 6 dB gain", "values": _ONOFF,
     "hint": "Plays DSD files 6 dB louder, as loud as PCM. Some recordings may then distort: turn the volume down "
             "if they do."},
    {"key": "direct-sdm", "label": "DirectSDM", "values": _ONOFF},
    {"key": "multicore", "label": "Multicore DSP", "values": _ONOFF},
    {"key": "blocks", "label": "Blocks per cycle", "values": (("0", "Default"), *((str(n), str(n)) for n in range(1, 17)))},
    {"key": "log", "label": "Log file", "values": _ONOFF},
    {"key": "network", "label": "Control from network", "values": _ONOFF},
)
HQP_SETTINGS = {**{row["key"]: tuple(v for v, _ in row["values"]) for row in HQP_ROWS},
                "alsa-device": None}
# The start settings, settings.xml's <defaults> (scripts/host_agent.HQP_START — a test holds the two together): each
# a value of HQPlayer's lists, in the bounded form the agent takes
HQP_START = {
    # [0-9], never \d: Python's takes any script's digits, the agent's grammar ASCII's alone
    "start-mode": r"-1|0|1",
    "start-filter": r"[0-9]{1,3}", "start-filter1x": r"[0-9]{1,3}", "start-dither": r"[0-9]{1,3}",
    "start-samplerate": r"[1-9][0-9]{4,6}",
    "start-oversampling": r"[0-9]{1,3}", "start-oversampling1x": r"[0-9]{1,3}", "start-modulator": r"[0-9]{1,3}",
    "start-bitrate": r"[1-9][0-9]{6,8}",
}
# What the view says of HQPlayer's files beside them, never written: its
# output backend, and its CUDA offload (the benchmark's context)
HQP_READ_ONLY = ("output", "cuda")
HQP_DEVICE = re.compile(r"[A-Za-z0-9_]{1,15}-[0-9]{1,2}")
HQP_SET_VERB = "hqplayer-set"
HQP_SET_MAX = 240           # scripts/host_agent.HQP_SET_MAX, within a file name's 255 bytes
ANSWER_PATH = "/api/host/answer"
REQUESTS_DIR = Path(os.getenv("SAUTIUM_HOST_REQUESTS", "/run/sautium/requests"))
# An answer's text fields, as the agent bounds them (scripts/host_agent.py)
DETAIL_MAX = 2000
RELEASE_MAX = 64
REPORT_MAX = 4 * 1024 * 1024
# The diagnostics report's form and sections (scripts/host_agent.py says the
# same; a test holds them together), and the agent's floor on making one
REPORT_FORMAT = 2
MACHINE_SECTIONS = ("versions", "board", "power", "disk", "containers", "restarts")
LOG_SECTIONS = {"log: backend": "backend.log",
                "log: backend before the last update": "backend-before-update.log",
                "log: postgres": "postgres.log", "log: the host agent": "host-agent.log"}
DIAGNOSTICS_FLOOR = 600


def _read_key() -> Optional[bytes]:
    key = os.getenv("SAUTIUM_HOST_CHANNEL_KEY", "").strip()
    return key.encode("ascii") if len(key) == 64 and all(c in "0123456789abcdef" for c in key) else None


# Read at import, before the lifespan drops the credentials from the
# environment (serving.hold_secrets: config.SECRET_ENV names it), so no child
# of the node — an agent CLI, ffmpeg — inherits it
_KEY = _read_key()


def channel_key() -> Optional[bytes]:
    """The channel's key as the agent signs with it, or None when this node
    has no agent. The key is the hex text of 32 random bytes."""
    return _KEY


def available() -> bool:
    return channel_key() is not None


class NoChannel(RuntimeError):
    """This node has no host agent, or its requests folder is not mounted."""


def ask(verb: str) -> None:
    """Leave the request for `verb`: an empty file of that name in the
    requests folder. A request already waiting is the same request. The
    folder is the bind's, and whatever is in it is the node's own; the file
    is made without following a link the name may already be."""
    if verb not in VERBS or verb == "hqplayer-set":
        raise ValueError(f"no such request: {verb}")
    _leave(verb)
    logger.info("asked the host agent: %s", verb)


def _leave(name: str) -> None:
    if not available():
        raise NoChannel("this node has no host agent")
    try:
        folder = os.open(REQUESTS_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        raise NoChannel(f"the requests folder {REQUESTS_DIR} cannot be opened: {e.strerror}") from e
    try:
        os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder))
    finally:
        os.close(folder)


def ask_settings(name: str) -> None:
    """Leave the request for a batch of HQPlayer's settings (settings_name):
    one empty file, made in one open, its values in its name — so the
    agent takes the batch whole or, made while it drains, at its next run;
    never a part (HQP-HERE-2 O1). The agent reads names alone."""
    _leave(name)
    logger.info("asked the host agent: %s", name)


def settings_name(settings: dict, start: bool = False) -> str:
    """The one name of a batch of HQPlayer's settings,
    `hqplayer-set.<key>.<value>[.<key>.<value>…]`, each key and value checked
    as the agent checks it, the whole bounded as it bounds it — a page's
    mistake is a 422 and not a refusal from the host."""
    if not settings:
        raise ValueError("no setting asked")
    names = []
    for key, value in settings.items():
        value = str(value)
        if key in HQP_START:
            # only as read off HQPlayer's own lists (hqp_here.start_settings), never a page's number
            if not start:
                raise ValueError(f"{key} is read off HQPlayer, not asked")
            if not re.fullmatch(HQP_START[key], value):
                raise ValueError(f"{key} does not take {value!r}")
        elif key not in HQP_SETTINGS:
            raise ValueError(f"no such setting: {key}")
        else:
            allowed = HQP_SETTINGS[key]
            if (allowed is None and not HQP_DEVICE.fullmatch(value)) or (allowed is not None and value not in allowed):
                raise ValueError(f"{key} does not take {value!r}")
        names.append(f".{key}.{value}")
    name = HQP_SET_VERB + "".join(names)
    if len(name.encode()) > HQP_SET_MAX:
        raise ValueError("too many settings at once")
    return name


def read_hqplayer(text: Optional[str]) -> Optional[dict]:
    """An HQPlayer verb's report as the node keeps it — what the host sees of
    HQPlayer here (scripts/host_agent.hqp_state) — its known fields alone,
    each of its form; None for anything else."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None

    def word(value, limit=120):
        return value[:limit] if isinstance(value, str) else None

    unit = data.get("unit")
    if isinstance(unit, dict):
        unit = {"name": word(unit.get("name")), "made": unit.get("made") is True,
                "loaded": unit.get("loaded") is True, "runs_hqplayer": unit.get("runs_hqplayer") is True,
                "active": word(unit.get("active"), 32), "sub": word(unit.get("sub"), 32),
                "result": word(unit.get("result"), 32), "boot": word(unit.get("boot"), 32)}
    else:
        unit = None
    cards = [{"id": word(c.get("id"), 15), "name": word(c.get("name"), 80)}
             for c in (data.get("cards") or [])[:16]
             if isinstance(c, dict) and isinstance(c.get("id"), str) and re.fullmatch(r"[A-Za-z0-9_]{1,15}", c["id"])]
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    kept = {}
    for key in (*HQP_SETTINGS, *HQP_START, *HQP_READ_ONLY):
        value = settings.get(key)
        kept[key] = value[:32] if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value) else None
    answering = data.get("answering")
    at = data.get("at")
    return {"at": float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0 else None,
            "binary": word(data.get("binary"), 200), "unit": unit, "cards": cards,
            "settings": kept if unit else None,
            "answering": answering if isinstance(answering, bool) else None}


def read_power(text: Optional[str]) -> Optional[dict]:
    """The power verb's report as the node keeps it (scripts/host_agent
    .power_report): the board's model, the current the supply negotiated in
    mA and whether the firmware lets USB draw its high current — each of its
    form or None; None for anything else. Beside them `machine`
    (host_agent.machine_power, PI-POWER-1): logind's word on turning the
    machine off and restarting it, whether the user's services linger, and
    what holds the shutdown — None where the read carried none."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    model, current, high = data.get("model"), data.get("max_current_ma"), data.get("usb_high")
    return {"model": model[:120] if isinstance(model, str) else None,
            "max_current_ma": current if isinstance(current, int) and not isinstance(current, bool)
            and 0 < current < 100_000 else None,
            "usb_high": high if isinstance(high, bool) else None,
            "machine": _read_machine(data.get("machine"))}


_LOGIND_WORDS = {"yes", "no", "challenge", "na"}


def _read_machine(data) -> Optional[dict]:
    if not isinstance(data, dict):
        return None
    held = [{"who": h["who"][:80], "why": h["why"][:160]} for h in (data.get("held") or [])[:4]
            if isinstance(h, dict) and isinstance(h.get("who"), str) and isinstance(h.get("why"), str)]
    return {**{verb: data[verb] if isinstance(data.get(verb), str) and data[verb] in _LOGIND_WORDS else None
               for verb in POWER_VERBS},
            "linger": data.get("linger") is True, "held": held}


def read_report(text: Optional[str]) -> Optional[dict]:
    """A kept diagnostics report as {"made_at": epoch, "sections": {name:
    text}} — the known sections alone, each a text — or None: no report, or
    one in a form this release does not read (an agent's body of an older
    release wrote one text)."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != REPORT_FORMAT \
            or not isinstance(data.get("made_at"), int) or not isinstance(data.get("sections"), dict):
        return None
    known = (*MACHINE_SECTIONS, *LOG_SECTIONS)
    return {"made_at": data["made_at"],
            "sections": {name: value for name, value in data["sections"].items()
                         if name in known and isinstance(value, str)}}


def report_page(text: str) -> dict:
    """The report as the page shows it — text, read by a person and never
    parsed — and when it was made."""
    report = read_report(text)
    if report is None:
        return {"report": text, "made_at": None}
    body = "".join(f"== {name}\n{value}\n" for name, value in report["sections"].items())
    return {"report": body,
            "made_at": datetime.fromtimestamp(report["made_at"], tz=timezone.utc).isoformat()}


# Who waits for an answer of a verb, on the loop the answer route runs on
_waiters: dict = {}


def expect(verb: str) -> "asyncio.Future":
    """A future the next answer of `verb` completes with its outcome — made
    BEFORE the request is left, so an answer as quick as the agent can be
    is not missed. On this process's loop; the caller drops it with
    `forget` when it stops waiting."""
    future = asyncio.get_running_loop().create_future()
    _waiters.setdefault(verb, set()).add(future)
    return future


def forget(verb: str, future: "asyncio.Future") -> None:
    _waiters.get(verb, set()).discard(future)


def answered(verb: str, outcome: str) -> None:
    """The answer route took an answer of `verb`: whoever waits is woken."""
    for future in _waiters.pop(verb, set()):
        if not future.done():
            future.set_result(outcome)
