"""HQPlayer on this machine, as the node knows it (HQP-SERVICE-1, B-228).

Three sources, each an event, never a timer:

- **The host's word.** The host agent's answer to every HQPlayer verb carries
  what the host sees (scripts/host_agent.hqp_state): the one unit the HOST
  recorded (`./sautium hqplayer`), its state after the act, the machine's
  sound cards, HQPlayer's allowlisted settings. Kept per verb in
  host_requests; the newest is the host's view (host_view).
- **HQPlayer's own control**, asked when something happens — the screen
  opened, a verb answered, the DAC heard leaving or coming back — never on a
  timer: answered = running, refused = stopped, accepted and silent (or a
  connect that times out: its control thread gone) = not answering
  (`look`).
- **The DAC.** The kernel says when a sound card comes and goes: a
  NETLINK_KOBJECT_UEVENT socket, which an unprivileged process may listen on
  (the kernel's uevent group admits it), read by one thread blocked in its
  `recv` — the shape of mount_watch. The card's id comes from sysfs (read
  at its arrival, kept for its leaving, when sysfs has nothing left of it)
  and is compared with HQPlayer's device by NAME (`hw:CARD=<id>`, from its
  settings.xml through the read-only mount): only HQPlayer's DAC is said.

What HQPlayer does when its DAC goes while it plays (read on the Pi master,
2026-11-30 → 12-01, HQP-SERVICE-1 §1): its output engine's stop never
returns, its control takes connections and answers nothing, hours later its
control thread ends — and the DAC's return revives nothing. A restart does.
So at the DAC's return the node asks HQPlayer once, and when it does not
answer, asks the host agent for the restart itself (§3.3's four conditions:
the DAC is HQPlayer's, it did not answer, the host recorded the unit, the
agent is there) — once per return — and says so. After a restart the node
asked for, HQPlayer starts from its file's defaults: the node puts back the
DSP it last read when HQPlayer answers again, while it plays to it
(`restarted`, the HQPlayer backend's attach).

Only where a host agent is installed and HQPlayer is the one the node drives
on its own machine; the DAC only where the kernel offers the socket (Linux).

**HQPlayer's own word on its transport** (HQP-HERE-1, B-233): while the
node's output is elsewhere, nothing of the node's reads HQPlayer here — yet
HQPlayer playing for Roon, HQPlayer Client or another node takes the
machine's CPU as a listen of the node's own does. So while the node drives
an HQPlayer here and does not play to it, its link keeps one read-only
subscribed connection (hqp_link._Watch) and HQPlayer's pushed PLAYING is the
second source of the switch the background work waits on
(load_meter.listening, source `hqplayer_here`). While the node plays to it,
the output's own status says the same (`hqplayer_plays`) and no watch is
held: one observer of HQPlayer here at a time (`follow`). Wherever a pick is
on this machine — a host agent or not.
"""

import errno
import logging
import re
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import host_channel

logger = logging.getLogger(__name__)

NETLINK_KOBJECT_UEVENT = 15
_UEVENT_GROUP_KERNEL = 1
SYS = Path("/sys")
_CARD = re.compile(r"card(\d+)")
_CARD_ID = re.compile(r"[A-Za-z0-9_]{1,15}")
# A restart at a DAC's return is asked once per return, and not again
# within this of the last one the node asked for itself
RESTART_FLOOR_S = 60.0
# A DSP kept before a restart is put back by that restart's answer alone
DSP_KEPT_S = 15 * 60.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# -- the host's view -------------------------------------------------------------

def host_view() -> Optional[Dict[str, Any]]:
    """The newest answer of an HQPlayer verb, as the host saw HQPlayer then,
    and when — None before any."""
    from db_pool import db_query
    # By when the host read it (the report's own `at`): an answer sent again
    # after the node missed it moves answered_at and keeps the older report
    rows = db_query("SELECT report FROM host_requests "
                    "WHERE verb::text LIKE 'hqplayer%%' AND report IS NOT NULL")
    views = [v for v in (host_channel.read_hqplayer(r["report"]) for r in rows) if v is not None]
    if not views:
        return None
    view = max(views, key=lambda v: v.get("at") or 0)
    view["at"] = datetime.fromtimestamp(view["at"], tz=timezone.utc).isoformat() if view.get("at") else None
    return view


def controllable(view: Optional[Dict[str, Any]]) -> bool:
    """The host recorded a unit that is there and runs HQPlayer."""
    unit = (view or {}).get("unit") or {}
    return bool(unit.get("loaded") and unit.get("runs_hqplayer"))


def stopped_by_host() -> bool:
    """The host's last word has HQPlayer's unit stopped (inactive, or
    failed) — never asked of HQPlayer itself."""
    if not host_channel.available():
        return False
    return ((host_view() or {}).get("unit") or {}).get("active") in ("inactive", "failed")


def here():
    """The link of the HQPlayer this node drives, when it is on this machine
    — as the link decided (HqpLink.here)."""
    from playback import hqp_link
    link = hqp_link.selected()
    return link if link is not None and link.here else None


# -- HQPlayer's own word -----------------------------------------------------------

def look() -> Optional[str]:
    """Ask HQPlayer here once: `running`; `stopped` — its port refused, or
    the host's last word says the unit is not active; `not_answering` — it
    took the connection and said nothing, the connect timed out (its control
    thread gone), or a build of ours it never finished (whose own word is
    "restart HQPlayer"); `building` — a build of ours under way; or None
    where the node drives no HQPlayer here."""
    link = here()
    if link is None:
        return None
    from playback import hqp_link
    try:
        why = link.probe()
    except hqp_link.NotAnswering:
        return "not_answering"
    except hqp_link.Building:
        build = link.build.state or {}
        return "not_answering" if build.get("unfinished") else "building"
    except (hqp_link.Dropped, hqp_link.NotChosen):
        return None
    if why is None:
        return "running"
    if stopped_by_host():
        return "stopped"
    # The dial's own reason, as the link kept it (a circuit the last failed
    # connect opened stands for that connect): refused is a port nobody
    # listens on; a connect that timed out, a control thread gone
    reason = f"{why} {link.unreachable_why}".lower()
    return "stopped" if "refused" in reason else "not_answering"


# -- HQPlayer's own word on its transport (HQP-HERE-1) ------------------------------

SOURCE = "hqplayer_here"
_watch_lock = threading.Lock()
_watching = None        # the hqp_link._Watch held now


def follow() -> None:
    """Hold the watch of HQPlayer here exactly while the node drives an
    HQPlayer on this machine and its output is not that HQPlayer — asked at
    every event that moves either (an output switch, a pick, the node's
    start), never on a timer. A watch let go clears its word first: the one
    that replaces it is the only one heard. The same events move whether a
    DAC away is the output's (dac_gone): the notices hear them."""
    global _watching
    from desktop.p2p import load_meter
    with _watch_lock:
        link = _wanted()
        current = _watching
        if current is not None and (link is None or current.link is not link
                                    or current.ended.is_set()):
            _watching = None
            current.link.unwatch(current)
            load_meter.listening.set(False, SOURCE)
        if link is not None and _watching is None:
            _watching = link.watch(_heard)
    # The DAC's notice stands only while the output is HQPlayer here
    # (dac_gone): a DAC away is said again at every event that moves that —
    # to the notices alone: the HQPlayer screen's DAC row is not the output's
    with _dac.lock:
        away = _dac.gone_since is not None
    if away:
        _notify_notices()


def _wanted():
    """The link to watch, or None: the node drives an HQPlayer here, its
    output is not that HQPlayer nor lent to a job that drives it (the
    benchmark, an AB sitting: their connection is HQPlayer's only one), and
    the node is not stopping."""
    link = here()
    if link is None:
        return None
    from playback import hqp_link
    from playback.manager import manager
    if hqp_link.stopping() is not None:
        return None
    active = manager.active
    if manager.held is not None or (active is not None and active.id == "hqplayer"):
        return None
    return link


def _heard(watch, playing: bool) -> None:
    """The watch's word, while it is the one held."""
    from desktop.p2p import load_meter
    with _watch_lock:
        if watch is not _watching:
            return
        load_meter.listening.set(playing, SOURCE)
    logger.info("HQPlayer here %s", "plays — the node's background work waits" if playing
                else "stopped playing")
    # The HQPlayer screen's Restart asks first while it plays (summary's `plays`)
    from routers.settings import _tell_library_streams
    _tell_library_streams("hqplayer_here")


def plays() -> bool:
    """HQPlayer here plays by the watch's word — for another app, while the
    node's output is elsewhere."""
    with _watch_lock:
        watch = _watching
    return watch is not None and watch.playing


def _watch_nudge() -> None:
    """Something says HQPlayer here may answer again: a watch waiting out its
    pause dials now."""
    with _watch_lock:
        watch = _watching
    if watch is not None:
        watch.nudge()


def _watch_lost(why: str) -> None:
    with _watch_lock:
        watch = _watching
    if watch is not None:
        watch.lost(why)


# -- the DAC ---------------------------------------------------------------------

class _Dac:
    """HQPlayer's DAC as the kernel last said it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cards: Dict[str, str] = {}         # "card3" → its id, while it is there
        self.heard = False                      # the uevent socket listens
        self.gone_since: Optional[str] = None   # HQPlayer's DAC left, and has not come back
        self.gone_card: Optional[str] = None    # ... which card it was (HQPlayer may be pointed elsewhere since)
        self.restart_at: Optional[float] = None  # the node's own last restart (monotonic)
        self.dsp: Optional[Dict[str, Any]] = None  # what HQPlayer played with when the node asked a restart
        self.dsp_at = 0.0                          # ... and when (monotonic): kept for one answer's time
        self.restarted_at: Optional[str] = None  # when the node last restarted HQPlayer by itself


_dac = _Dac()


def hqplayer_device() -> Optional[str]:
    """HQPlayer's output card here, by its id (`hw:CARD=<id>` in its
    settings.xml, read through the read-only mount), or None."""
    import hqp_library
    engine = hqp_library.local_engine()
    return engine.alsa_card if engine.read else None


def dac_state() -> Dict[str, Any]:
    """What the screen and the notices read: HQPlayer's card, whether the
    kernel's word is heard here, whether the card is present."""
    card = hqplayer_device()
    with _dac.lock:
        present = None if not _dac.heard or card is None else card in _dac.cards.values()
        gone = _dac.gone_since if card is not None and card == _dac.gone_card and not present else None
        return {"card": card, "heard": _dac.heard, "present": present, "gone_since": gone}


def dac_gone() -> Optional[str]:
    """When HQPlayer's DAC left, while it stays away — the notice
    `hqplayer.dac_gone` — or None. Said only where that DAC is the node's
    way to sound (B-415): the saved output is HQPlayer, the one this node
    drives is on this machine, HQPlayer plays to that card now, and the
    host's word does not have it stopped (its last word: a unit stopped
    outside Sautium is heard at the host's next answer). With the output a renderer, the
    browser or another HQPlayer, or HQPlayer here not running, a card gone
    is the DAC row of HQPlayer on this machine alone: Sautium has no output
    of its own to a DAC. Every event that moves the output or the pick says
    the set again (follow), the host's word too (routers.host)."""
    with _dac.lock:
        if _dac.gone_since is None:
            return None
    from routers.settings import _read
    if _read("output.type") != "hqplayer" or here() is None or stopped_by_host():
        return None
    return dac_state()["gone_since"]


def _card_id(devpath: str) -> Optional[str]:
    try:
        raw = (SYS / devpath.lstrip("/") / "id").read_bytes()[:64].decode("ascii", "replace").strip()
    except OSError:
        return None
    return raw if _CARD_ID.fullmatch(raw) else None


def _initial_cards() -> Dict[str, str]:
    cards = {}
    for entry in sorted((SYS / "class" / "sound").glob("card*")):
        if _CARD.fullmatch(entry.name):
            try:
                raw = (entry / "id").read_bytes()[:64].decode("ascii", "replace").strip()
            except OSError:
                continue
            if _CARD_ID.fullmatch(raw):
                cards[entry.name] = raw
    return cards


def parse_uevent(data: bytes) -> Optional[Tuple[str, str, str]]:
    """(action, card, devpath) of a kernel uevent for a sound card — the
    card itself, not one of its devices (`controlC3`, `pcmC3D0p`) — or None."""
    fields = data.split(b"\0")
    values = {}
    for field in fields[1:]:
        key, sep, value = field.partition(b"=")
        if sep:
            values[key.decode("ascii", "replace")] = value.decode("utf-8", "replace")
    if values.get("SUBSYSTEM") != "sound" or values.get("ACTION") not in ("add", "remove"):
        return None
    devpath = values.get("DEVPATH", "")
    card = devpath.rsplit("/", 1)[-1]
    if not _CARD.fullmatch(card):
        return None
    return values["ACTION"], card, devpath


def heard(action: str, card: str, devpath: str) -> None:
    """A sound card came or went: kept by its id, and when it is HQPlayer's,
    said — the notice, the screen — and at its return HQPlayer asked."""
    if action == "add":
        card_id = _card_id(devpath)
        if card_id is None:
            return
        with _dac.lock:
            _dac.cards[card] = card_id
    else:
        with _dac.lock:
            card_id = _dac.cards.pop(card, None)
    if card_id is None or card_id != hqplayer_device():
        return
    _present(card_id, action == "add")


def _present(card_id: str, present: bool) -> None:
    """HQPlayer's DAC is there or not, as the kernel or a reading of the
    cards said: its leaving kept with when, its return said and HQPlayer
    asked (_at_return)."""
    with _dac.lock:
        if not present:
            if _dac.gone_since is None or _dac.gone_card != card_id:
                _dac.gone_since, _dac.gone_card = _now(), card_id
            back = False
        else:
            back = _dac.gone_since is not None and _dac.gone_card == card_id
            if back:
                _dac.gone_since = _dac.gone_card = None
    logger.info("HQPlayer's DAC %s %s", card_id, "came back" if back else "is there" if present else "left")
    # HQPlayer plays nothing without its DAC, and one that played as it left
    # pushes nothing more (B-231): its word goes now; at the return it is asked again
    if present:
        _watch_nudge()
    else:
        _watch_lost("its DAC left")
    _said()
    if back:
        threading.Thread(target=_at_return, name="hqp-dac-return", daemon=True).start()


def _read_cards() -> None:
    """The cards read again from sysfs — at the start, and after a burst of
    events the socket could not hold (ENOBUFS): HQPlayer's DAC said as it
    is found."""
    cards = _initial_cards()
    with _dac.lock:
        _dac.cards = cards
    card = hqplayer_device()
    if card is not None:
        with _dac.lock:
            gone = _dac.gone_since is not None and _dac.gone_card == card
        present = card in cards.values()
        if present == gone or not present:     # a change, or away at the start
            _present(card, present)


def _notify_notices() -> None:
    from db_pool import db_execute
    try:
        db_execute("NOTIFY sautium_notices")
    except Exception:
        logger.exception("the DAC's notice was not raised")


def _said() -> None:
    """The notices and the HQPlayer screen hear it."""
    from routers.settings import _tell_library_streams
    _notify_notices()
    _tell_library_streams("hqplayer_here")


def restarts_at_return() -> bool:
    """The node can restart HQPlayer here by itself: a host agent, and the
    unit the host recorded runs HQPlayer (what _at_return asks of both)."""
    return host_channel.available() and controllable(host_view())


def _at_return() -> None:
    """The DAC is back: HQPlayer asked once; one that does not answer is
    restarted by the host agent — HQPlayer wedged when its DAC went while it
    played, and plays for nobody until then."""
    said = look()
    if said != "not_answering":
        logger.info("HQPlayer's DAC is back and HQPlayer is %s: nothing to do", said or "not this node's")
        return
    if not host_channel.available():
        logger.info("HQPlayer does not answer since its DAC came back; no host agent here to restart it")
        return
    if not controllable(host_view()):
        logger.info("HQPlayer does not answer since its DAC came back; the host has no unit of it recorded")
        return
    with _dac.lock:
        if _dac.restart_at is not None and time.monotonic() - _dac.restart_at < RESTART_FLOOR_S:
            return
        _dac.restart_at = time.monotonic()
    ask_restart(by_node=True)
    logger.warning("HQPlayer did not answer after its DAC came back: the host agent restarts it")


def _playing_here() -> bool:
    """The node plays to HQPlayer here: its output is HQPlayer, the one this
    node drives, on this machine."""
    from playback.manager import manager
    active = manager.active
    return active is not None and active.id == "hqplayer" and here() is not None


def _lists(c) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """HQPlayer's State and the lists that name it, asked in one command
    sequence on `c`; None unless every one answered."""
    state = c.get_state()
    if state is None:
        return None
    lists = {"modes": c.get_modes(), "rates": c.get_rates(),
             "filters": c.get_filters(), "shapers": c.get_shapers()}
    return None if None in lists.values() else (state, lists)


def _named(state: Dict[str, Any], lists: Dict[str, Any]) -> Dict[str, Any]:
    """The selection State reports, by what HQPlayer's own lists call it —
    the mode and the filters and the shaper by name, the rate in Hz (0:
    its Auto entry): what a put-back is judged by, since an index names
    another item in another mode's list or another build's."""
    def name(rows, index, key="name"):
        return next((r[key] for r in rows or () if r["index"] == index), None)

    return {"mode": name(lists.get("modes"), state.get("mode")),
            "rate": name(lists.get("rates"), state.get("rate"), "rate"),
            "filter": name(lists.get("filters"), state.get("filterNx")),
            "filter1x": name(lists.get("filters"), state.get("filter1x")) if state.get("slots_reported") else None,
            "shaper": name(lists.get("shapers"), state.get("shaper"))}


def _words(names: Dict[str, Any]) -> str:
    """A selection as the log says it: `PCM, 1x <name>, Nx <name>, <shaper>, 768 kHz`."""
    rate = names.get("rate")
    return ", ".join(str(w) for w in (
        names.get("mode"),
        f"1x {names['filter1x']}" if names.get("filter1x") else None,
        f"Nx {names['filter']}" if names.get("filter") else None,
        names.get("shaper"),
        None if rate is None else "Auto rate" if rate == 0
        else f"{rate / 1e6:g} MHz" if rate >= 1_000_000 else f"{rate / 1000:g} kHz") if w)


def dsp_snapshot() -> Optional[Dict[str, Any]]:
    """The DSP HQPlayer here plays with, as a DSP change names it (the filter
    and the shaper by name: a restart may come back in another mode, whose
    list numbers them otherwise) and, under `names`, as a read-back judges
    it (_named): HQPlayer asked now, or — when it does not answer — what the
    HQPlayer backend read of it last (its held State and the lists of that
    State's own mode). None when neither is to be had."""
    link = here()
    if link is None:
        return None
    reads = None
    try:
        with link.asking() as c:
            reads = _lists(c)
    except (ConnectionError, OSError) as e:
        logger.debug("HQPlayer's DSP not read before its restart: %s", e)
    if reads is None:
        from playback.manager import manager
        active = manager.active
        held = getattr(active, "_rate_reads", None) if active is not None and active.id == "hqplayer" else None
        if held is None or held[0] is None or held[1] is None:
            return None
        reads = held
    state, lists = reads
    names = _named(state, lists)
    return {"mode": state.get("mode"), "rate": state.get("rate"),
            "filter": names["filter"], "filter1x": names["filter1x"], "shaper": names["shaper"],
            "matrix_profile": state.get("matrix_profile") or None,
            "convolution": state.get("convolution"), "names": names}


def read_back() -> Optional[Dict[str, Any]]:
    """What HQPlayer here plays with now, by name (_named), asked of it —
    never the node's own reads; None when it did not answer."""
    link = here()
    if link is None:
        return None
    with link.asking() as c:
        reads = _lists(c)
    return None if reads is None else _named(*reads)


class NotRead(Exception):
    """HQPlayer's start settings cannot be read off it now: the words say why."""


# The <defaults> keys of a mode's selection, by GetModes' value (0 PCM, 1 SDM): (Nx, 1x, shaper, rate)
_START_KEYS = {0: ("start-filter", "start-filter1x", "start-dither", "start-samplerate"),
               1: ("start-oversampling", "start-oversampling1x", "start-modulator", "start-bitrate")}


def start_settings() -> Dict[str, str]:
    """What HQPlayer here plays with now, as its start settings (B-305 item 1): settings.xml's <defaults> keys of
    the mode and of that mode's selection, each the `value` HQPlayer's own lists give the item State points to — the
    file keeps values, not places (H1, proved on the lab: HQP-HERE-2 § 2.2). The other mode's keys stay as the file
    holds them; an Auto rate leaves the file's rate (its limit). [source] is refused: which mode's lists its State
    points into is not proved (the shapers of PCM and the modulators of SDM differ), and a guess written is a start
    with another selection."""
    link = here()
    if link is None:
        raise NotRead("HQPlayer is not on this computer")
    from playback.manager import OutputHeld, manager
    # a run lent the output plays its own test selection: never one to start with
    if manager.held is not None:
        raise NotRead(str(OutputHeld(manager.held)))
    try:
        with link.asking() as c:
            reads = _lists(c)
    except (ConnectionError, OSError) as e:
        raise NotRead(f"HQPlayer did not answer ({e}): what it plays with is read off it") from e
    if reads is None:
        raise NotRead("HQPlayer did not answer: what it plays with is read off it")
    state, lists = reads

    def item(rows, index):
        return next((r for r in rows if r["index"] == index), None)

    mode = item(lists["modes"], state["mode"])
    if mode is None:
        raise NotRead("HQPlayer's mode is not one of its own list")
    if mode["value"] not in _START_KEYS:
        raise NotRead("HQPlayer is on [source], which keeps a selection per mode: choose PCM or SDM first")
    nx, x1, shaper, rate = _START_KEYS[mode["value"]]
    picked = {nx: item(lists["filters"], state["filterNx"]), shaper: item(lists["shapers"], state["shaper"])}
    if None in picked.values():
        raise NotRead("HQPlayer's filter or shaper is not in its own lists")
    # the 1x slot only where HQPlayer reports it set: HQPlayer 5 has none (its exit would drop the key), and an
    # unset one leaves the file's
    if state["slots_reported"] and state["filter1x"] >= 0:
        picked[x1] = item(lists["filters"], state["filter1x"])
        if picked[x1] is None:
            raise NotRead("HQPlayer's 1x filter is not in its own lists")
    settings = {"start-mode": str(mode["value"]), **{k: str(v["value"]) for k, v in picked.items()}}
    hz = (item(lists["rates"], state["rate"]) or {}).get("rate")
    if hz:
        settings[rate] = str(hz)
    return settings


def answered_on_the_host() -> None:
    """The host's agent heard HQPlayer here answer: the node's link to it
    dials at once again (HqpLink.answered_elsewhere)."""
    link = here()
    if link is not None:
        link.answered_elsewhere()
    _watch_nudge()


def remember_dsp() -> None:
    """Before a restart the node asks for (a restart, a setting): the DSP
    HQPlayer plays with, put back by after_restart."""
    snapshot = dsp_snapshot()
    with _dac.lock:
        _dac.dsp, _dac.dsp_at = snapshot, time.monotonic()


def ask_restart(by_node: bool) -> None:
    """The host agent asked to restart HQPlayer — by a person on the
    screen, or by the node at the DAC's return. What HQPlayer plays with is
    kept first: it starts again from its file's defaults, and the node puts
    its own DSP back once it answers (after_restart)."""
    from routers.host import leave_request
    remember_dsp()
    leave_request("hqplayer-restart")
    if by_node:
        with _dac.lock:
            _dac.restarted_at = _now()
        _said()


def after_restart(outcome: str, view: Optional[Dict[str, Any]]) -> None:
    """The host agent answered a restart the node asked for (a restart, or a
    setting, which restarts HQPlayer to take it): once HQPlayer
    answers again, and only while the node plays to it, the DSP it played
    with goes back (Q10) — the queue follows by the HQPlayer backend's own
    return (it hands HQPlayer the queue afresh). Once a restart."""
    with _dac.lock:
        dsp, _dac.dsp = _dac.dsp, None
        # One the agent never answered (a run that ended early) is no
        # snapshot of what plays now: the agent's slowest act is minutes
        if time.monotonic() - _dac.dsp_at > DSP_KEPT_S:
            dsp = None
    # A setting whose start failed was put back and started again: HQPlayer
    # answers as it did before, from its file's defaults all the same
    if dsp is None or outcome not in ("done", "failed") or (view or {}).get("answering") is not True:
        return
    if not _playing_here():
        logger.info("HQPlayer restarted; the node does not play to it, so its DSP stays as it started")
        return
    from playback import hqp_backend
    wanted = dsp.pop("names")
    # the rate by what it is, not by its place: a setting that restarts HQPlayer (48k DSD, the SDM pack, the
    # device) moves its rate list with no mode moved
    dsp["rate"], dsp["rate_in_hz"] = wanted["rate"], wanted["rate"] is not None
    try:
        said = hqp_backend.change_dsp(dsp, whole=True)
        back = read_back()
    except (ConnectionError, OSError) as e:
        logger.warning("HQPlayer restarted; its DSP was not put back (%s): %s", _words(wanted), e)
        return
    # Judged by what HQPlayer reads back, never by its Set*'s acceptance:
    # five put-backs on the master each accepted, and the filters stayed
    # HQPlayer's start defaults (B-305)
    if back is None:
        logger.warning("HQPlayer restarted; its DSP was sent back (%s) and HQPlayer did not answer what it "
                       "took (%s)", _words(wanted), said.get("failed") or "nothing refused")
        return
    missed = {k: (v, back.get(k)) for k, v in wanted.items() if v is not None and back.get(k) != v}
    if missed:
        logger.warning("HQPlayer restarted; its DSP put back did not hold: asked %s, it reads %s (%s)",
                       _words(wanted), _words(back), said.get("failed") or "nothing refused")
    else:
        logger.info("HQPlayer restarted; its DSP put back: %s", _words(back))


def restarted_by_node() -> Optional[str]:
    """When this process last restarted HQPlayer by itself (the page's
    passive toast says it once), or None."""
    with _dac.lock:
        return _dac.restarted_at


def _watch(sock: socket.socket) -> None:
    while True:
        try:
            data = sock.recv(1 << 16)
        except OSError as e:
            if e.errno == errno.ENOBUFS:
                # A burst the socket could not hold (a hub coming up, udev's
                # own trigger): what was lost is read off sysfs
                logger.info("sound-card events were lost in a burst: the cards read again")
                _read_cards()
                continue
            logger.error("the kernel's sound-card events are no longer heard: %s", e)
            with _dac.lock:
                _dac.heard = False
            return
        event = parse_uevent(data)
        if event is not None:
            try:
                heard(*event)
            except Exception:
                logger.exception("a sound card's event was not taken")


def start() -> bool:
    """The DAC's watch, where the kernel offers its events (Linux) and a host
    agent is installed: the cards present read once, then one thread blocked
    in the socket's `recv`. False where it is not heard — said once."""
    if not host_channel.available() or not hasattr(socket, "AF_NETLINK"):
        return False
    try:
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT)
        # Port 0: the kernel picks one. This process is PID 1 of its
        # container, in the host's network namespace — where the host's own
        # PID 1 (systemd) holds port 1
        sock.bind((0, _UEVENT_GROUP_KERNEL))
    except OSError as e:
        logger.info("a DAC's leaving is not heard here (the kernel's events: %s)", e)
        return False
    with _dac.lock:
        _dac.heard = True
    _read_cards()
    threading.Thread(target=_watch, args=(sock,), name="hqp-dac-watch", daemon=True).start()
    with _dac.lock:
        cards = sorted(_dac.cards.values())
    logger.info("sound cards heard: %s", ", ".join(cards) or "none yet")
    return True


def summary(asked: bool = False) -> Dict[str, Any]:
    """The HQPlayer screen's block: whether this node may act on HQPlayer
    here, the host's view, the DAC, and — `asked` — HQPlayer's own word now."""
    view = host_view() if host_channel.available() else None
    link = here()
    return {"agent": host_channel.available(), "here": link is not None,
            "host": view, "controllable": controllable(view), "rows": host_channel.HQP_ROWS,
            "dac": dac_state(), "answer": look() if asked and link is not None else None,
            "restarted_by_node": restarted_by_node(), "plays": plays()}
