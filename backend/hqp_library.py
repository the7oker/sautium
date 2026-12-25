"""
The HQPlayer library as a source of album variants.

HQPlayer — Desktop or Embedded — scans its own library and answers
<LibraryGet/> with every directory and file it holds, tags included. A copy
of an album that lives there (a disk on an HQPlayer Embedded box, a share it
mounts, a hi-res subset copied to it) is one more VARIANT of the album, the
same thing a CD rip next to a vinyl rip already is, located at that HQPlayer
(album_variants.location = 'hqplayer'); its files are hqp_library_files,
media_files' mirror without bytes. The entries go through the scanner's own
import (scanner.import_metadata), so an album a local scan already minted
gains a variant instead of a twin and keeps its analysis, chromaprint and
listening history — the same UUID v5 identity from the same tags. HQPlayer
reads FLAC tags as our scanner does (99.7 % identical on the reference
library, 2026-09-27); mp3 tags it reads worse (ID3v1 truncation, encodings,
folder names standing in), a known limit.

A sync is explicit (the HQPlayer screen's Library block, since 2026-09-28;
`python -m hqp_library`) or
event-driven: the HQPlayer output re-checks <LibraryGetHash/> when it
attaches or reconnects — and syncs a library with no hash (an HQPlayer 5,
speaks_5) whole at its link's first answer alone. A sync never removes rows;
forgetting files the library no longer lists is the explicit, confirmed rescan
(`forget_missing`), which keeps the scanner's guard against an empty answer.

Protocol facts (verified 2026-09-27 against Desktop 6 and Embedded 6, engine
6.2.3): the whole library comes back as ONE line of XML (39 618 files,
7.4 MB, 1.2 s), declared utf-8 but carrying raw bytes from tags;
LibraryFile.hash is an MD5 of the file name and LibraryDirectory.hash of
the directory path — change detection only; about 11 % of files have no
`number` (the file name's leading digits stand in); disc numbers exist only
as folder names; the per-file `artist` appears only when it differs from
the directory's (compilations, classical).
"""

import argparse
import functools
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

import psycopg2
from sqlalchemy import text

from caa import fill_held_album_covers
from canon.identity import ORPHAN_TRACK_SQL
from compare_key import fold
from credits import derive_composers, derive_left, lock_credits, split_names
from database import get_db_context
from db_pool import db_execute, db_query, db_query_one, id_batches, transaction
from hqplayer_client import connect_address, read_xml
from scanner import (ALBUM_HELD_BY_NOTHING, AUDIO_EXTENSIONS, FileSink, audio_format, fit_tags, folder_stripes,
                     import_metadata, name_by_discs, without_rights_societies)
from sql_queries import ARTIST_UNCREDITED
from uuid_utils import is_lossless

logger = logging.getLogger(__name__)


_HASH_TIMEOUT = 10.0
# The whole library in one answer. 39k files took 1.2 s from Desktop; an
# Embedded box scanning a share may answer slower. Its line may run to tens
# of megabytes, past what the client takes from any other answer.
_LIBRARY_TIMEOUT = 300.0
_LIBRARY_LIMIT = 1024 * 1024 * 1024
# What a box says about itself is shown and stored: a name, never a control
# or line-separating character, so long at most. A library hash is a token
# of plain ASCII.
_FACT_MAX = 200
_FACT_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_HASH_FORM = re.compile(rb'value="([0-9A-Za-z+/=_.:-]{0,256})"')   # empty: no library
_HASH_TOLD = re.compile(rb'\bvalue="')
# GetInfo's and LibraryGetHash's answers are a line of attributes: what any
# box that answers discovery may send for them
_FACTS_LIMIT = 64 * 1024
_DISC_FOLDER = re.compile(r"^(?:cd|disc|disk)\s*[-_ .]?\s*0*(\d{1,2})(?!\d)", re.I)
_LEADING_DIGITS = re.compile(r"^\s*(\d{1,3})(?!\d)")

Entry = Tuple[str, Dict[str, Any]]

# The revision of what a sync reads of each file (hqp_endpoints.
# library_read_rev): a library last read under an older one is read whole by
# its next sync, its known files included, whatever its hash says. Rev 1,
# 2026-11-21: the composer (CREDITS-1-DESIGN §3.5); rev 2, 2026-11-22: a
# placeholder composer is none, a comma list its writers (§12.6).
LIBRARY_READ_REV = 2


def _command(host: str, port: int, xml: str, timeout: float,
             limit: Optional[int] = None) -> bytes:
    """One control-port request, one newline-framed line of XML back — on the
    HQPlayer's link (playback.hqp_link), where every request of this node to
    it goes: never into a build's silence, never beside another request."""
    from playback import hqp_link
    return hqp_link.link_for(host, port).ask_raw(xml, timeout, limit)


def _fact(value: str) -> str:
    return _FACT_CONTROL.sub("", value)[:_FACT_MAX]


def get_info(host: str, port: int) -> Dict[str, str]:
    """What HQPlayer says about itself: name (the machine's on Desktop, a
    generic "HQPlayerEmbedded" on a box), product, and its build (version,
    engine, platform — note_info)."""
    line = _command(host, port, "<GetInfo/>", _HASH_TIMEOUT, _FACTS_LIMIT).decode("utf-8", "replace")
    out = {}
    for k in ("name", "product", "version", "engine", "platform"):
        m = re.search(rf'\b{k}="([^"]*)"', line)
        out[k] = _fact(m.group(1)) if m else ""
    return out


_DISCOVER_TIMEOUT = 1.5


def parse_discover(reply: bytes) -> Optional[Dict[str, str]]:
    """The answer to HQPlayer's own discovery datagram —
    `<discover name="STUDIO-PC" result="NA" version="Signalyst HQPlayer Desktop 6"/>`
    — as name + product (the version string names the product, major
    included, so `is_embedded` reads it like GetInfo's). None for anything
    else on that port."""
    tag = re.search(r"<discover\b([^>]*)", reply.decode("utf-8", "replace"))
    if tag is None:
        return None
    out = {}
    for k in ("name", "version"):
        m = re.search(rf'\b{k}="([^"]*)"', tag.group(1))   # the XML prolog has a version too
        out[k] = _fact(m.group(1)) if m else ""
    return {"name": out["name"], "product": out["version"]}


def discover(host: str, port: int = 4321, timeout: float = _DISCOVER_TIMEOUT) -> Optional[Dict[str, str]]:
    """Is there an HQPlayer at this address? Its control port answers a
    `<discover/>` datagram (UDP, the same port number) with its name and
    product — what HQPlayer Client broadcasts for, verified 2026-09-28
    against Desktop 6 and Embedded 6. Sent unicast, so it crosses the
    docker bridge like the DLNA sweep's M-SEARCH does, and the reply comes
    back from 4321, which the bridge's port-restricted NAT lets through.
    None when nothing HQPlayer-shaped answered in time. The socket is
    CONNECTED to the address asked, so the kernel hands over only that
    box's datagrams — a stray or crafted reply from elsewhere on the LAN
    cannot name this HQPlayer; the wait is one deadline, whatever arrives."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(timeout)
        s.connect((connect_address(host), port))
        s.send(b"<discover/>\n")
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            s.settimeout(left)
            try:
                data = s.recv(4096)
            except socket.timeout:
                return None
            facts = parse_discover(data)
            if facts is not None:
                return facts
    except OSError:
        return None
    finally:
        s.close()


def version_major(version: Optional[str]) -> Optional[int]:
    """<GetInfo version="5.17.3"/>'s major — the product generation, as
    Desktop and Embedded both number it; None for none."""
    m = re.match(r"\s*(\d{1,2})\b", version or "")
    return int(m.group(1)) if m else None


def speaks_5(info: Dict[str, str]) -> bool:
    """Does the HQPlayer that gave this <GetInfo/> speak 5's control
    protocol — the one place that says so: its version's major, read from
    what it says of itself, never configured. 5's protocol has no
    <LibraryGetHash/>, so its library has no hash to be known by (B-253);
    every other request of the node's is 5's too, and the readings 6 added
    (process_speed before 5.17, filter_junk, a filter's description,
    track_serial) are read as absent. A build that names no major is asked
    as a 6."""
    major = version_major(info.get("version"))
    return major is not None and major < 6


def current_hash(host: str, port: int, info: Dict[str, str]) -> Optional[str]:
    """The library's hash now (library_hash), None from an HQPlayer whose
    protocol has none — never asked of it."""
    return None if speaks_5(info) else library_hash(host, port)


def library_hash(host: str, port: int) -> Optional[str]:
    """The library's hash — empty when HQPlayer has no library; None when
    its answer tells none (a refusal, a request its build does not know —
    what a 5 asked it answers, B-253): such a library is known by its
    address, as a 5's is. A ConnectionError for a value that is not of the
    token's shape: never stored."""
    line = _command(host, port, "<LibraryGetHash/>", _HASH_TIMEOUT, _FACTS_LIMIT)
    m = _HASH_FORM.search(line)
    if m:
        return m.group(1).decode("ascii")
    if _HASH_TOLD.search(line):
        raise ConnectionError(
            f"HQPlayer at {host}:{port} gave no library hash: {line[:120]!r}")
    logger.warning("HQPlayer at %s:%s tells no library hash (%r): its library is known by its address",
                   host, port, line[:120])
    return None


def fetch_library(host: str, port: int) -> str:
    """The whole library as HQPlayer's XML text, decoded leniently."""
    return _command(host, port, '<LibraryGet picture="0"/>',
                    _LIBRARY_TIMEOUT, _LIBRARY_LIMIT).decode("utf-8", "replace")


def _int(value: Optional[str]) -> Optional[int]:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _float(value: Optional[str]) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _year(date: Optional[str]) -> Optional[int]:
    return int(date[:4]) if date and date[:4].isdigit() else None


def _disc_from_folder(dir_path: str) -> Optional[int]:
    m = _DISC_FOLDER.match(os.path.basename(dir_path))
    return int(m.group(1)) if m else None


def _leading_digits(name: str) -> Optional[int]:
    m = _LEADING_DIGITS.match(name)
    return int(m.group(1)) if m else None


def parse_library(xml_text: str) -> Tuple[List[Entry], Dict[str, int]]:
    """LibraryGet → (dir_path, metadata) entries in the shape
    scanner.extract_metadata returns, ready for scanner.import_metadata.
    Paths are stored with forward slashes (the form HQPlayer's own file://
    URIs take on every platform). Returns the entries and the counts of
    files seen and skipped as unsupported."""
    counts = {"files": 0, "unsupported": 0}
    root = read_xml(xml_text)
    entries: List[Entry] = []
    for d in root.iter("LibraryDirectory"):
        dir_path = (d.get("path") or "").replace("\\", "/").rstrip("/")
        if not dir_path:
            continue
        disc = _disc_from_folder(dir_path)
        dir_artist = d.get("artist") or None
        dir_date = d.get("date") or None
        dir_genre = d.get("genre") or None
        specs = {
            "sample_rate": _int(d.get("rate")),
            "bit_depth": _int(d.get("bits")),
            "bitrate": _int(d.get("bitrate")),
            "channels": _int(d.get("channels")),
        }
        for f in d.findall("LibraryFile"):
            counts["files"] += 1
            name = f.get("name") or ""
            stem, ext = os.path.splitext(name)
            ext = ext.lower()
            if ext not in AUDIO_EXTENSIONS:
                counts["unsupported"] += 1
                continue
            date = f.get("date") or dir_date
            metadata = {
                "file_path": f"{dir_path}/{name}",
                "title": f.get("song") or stem,
                "artist": f.get("artist") or dir_artist,
                "album_artist": dir_artist,
                "album": d.get("album") or None,
                "date": date,
                "release_year": _year(date),
                "genre": f.get("genre") or dir_genre,
                "track_number": _int(f.get("number")) or _leading_digits(name),
                "disc_number": disc or 1,
                "duration_seconds": _float(f.get("length")),
                "file_format": audio_format(ext),
                "is_lossless": is_lossless(audio_format(ext)),
                # the attribute's values split as a tag's (credits.split_names)
                "composers": split_names(
                    [c for c in [without_rights_societies(f.get("composer") or None)] if c]),
                "hqp_file_hash": f.get("hash"),
                "hqp_dir_hash": d.get("hash"),
                **specs,
            }
            metadata = fit_tags(metadata)
            metadata["title"] = metadata["title"] or stem
            entries.append((dir_path, metadata))
    return entries, counts


_ENDPOINT_COLS = ("id, name, host, port, product, hqp_name, library_hash, library_read_rev, last_synced_at, "
                  "hqp_version, hqp_engine, hqp_platform, cuda, host_cpu, host_cores, "
                  "host_gpu, host_ram_gb")


_GENERIC_NAMES = ("", "hqplayer", "hqplayerembedded", "hqplayerdesktop")


def label(name: Optional[str], product: Optional[str]) -> str:
    """What the UI calls an HQPlayer, everywhere it names one: the product —
    Desktop, Embedded — and the name that tells two apart (a Desktop's is
    its machine's), unless that name is the generic one a box gives itself
    ("HQPlayerEmbedded" says nothing the product does not)."""
    m = re.search(r"(desktop|embedded)", product or "", re.I)
    kind = f"HQPlayer {m.group(1).capitalize()}" if m else "HQPlayer"
    if fold(name).replace(" ", "") in _GENERIC_NAMES:
        return kind
    return f"{kind} · {name}"


def address_key(host: str, port: int, here: Optional[bool] = None) -> Tuple[str, int]:
    """One HQPlayer per box: this machine's aliases — localhost, the Docker
    host, its LAN address (is_here) — name the same HQPlayer, so they share
    a key; anywhere else the address is the key. `here`: is_here's answer,
    where the caller read it already."""
    if here is None:
        here = is_here(host)
    return ("here" if here else host.strip().lower(), int(port))


# The name of this machine's HQPlayer where the node shares the host's
# network: its pick and its registry row (B-362)
LOOPBACK = "127.0.0.1"
# The registry rows at one of this machine's addresses that are another
# HQPlayer, said once each (_settle_here)
_unproven_said: set = set()
# The loopback's row of this machine's HQPlayer is settled and registered by
# one contact at a time: a scan's thread and the attach's both land on it
_here_lock = threading.Lock()


def _by_loopback() -> bool:
    """The node shares the host's network (a launcher, a host-networked
    Docker node): an HQPlayer on this machine answers on its loopback. Not
    a bridged Docker node: its loopback is its own container."""
    from claude_code_runner import IN_DOCKER
    from config import settings
    return not (IN_DOCKER and not settings.sautium_host_network)


def _literal(host: str) -> Optional[Any]:
    try:
        return ipaddress.ip_address(host.strip().strip("[]"))
    except ValueError:
        return None


def _on_interface(host: str) -> bool:
    """`host` is an IPv4 address on one of this machine's interfaces right
    now — read off the interfaces themselves, never the Host guard's set,
    which keeps every address it learned until the process ends and holds
    SAUTIUM_HOST_IPS: a laptop that slept into another network no longer
    has the address it had, an Embedded box may (B-362)."""
    from tls_gen import detect_own_ipv4s
    return host.strip() in detect_own_ipv4s()


def is_here(host: str) -> bool:
    """Is the HQPlayer at `host` this machine's — the one answer every site
    asks: the pick's save and the start's, the registry's lookup, move and
    fold, the hardware stamped on a row, the way files reach HQPlayer, the
    picker's "this computer" (B-362). Where the node shares the host's
    network an address is this machine's while it is on its interfaces now
    (_on_interface) or is the loopback; a name, and every address on a
    bridged Docker node — whose interfaces are its container's, the host's
    given by SAUTIUM_HOST_IPS — is the Host guard's to say
    (auth_hmac.is_own_address)."""
    from auth_hmac import is_own_address
    literal = _literal(host) if host and _by_loopback() else None
    if literal is None:
        return is_own_address(host)             # unset counts as here, as the guard says
    return literal.is_loopback or _on_interface(str(literal))


def saved_as(host: str) -> str:
    """The address a pick of the HQPlayer at `host` is saved under: where
    the node shares the host's network (a launcher, a host-networked Docker
    node), an address of this machine's own interfaces — a LAN's, a
    tailnet's — is the loopback, which no change of network takes away: the
    master Pi, moved from Wi-Fi to the wire, kept a pick of an address it no
    longer had (B-362). A name, the loopback and another machine's address
    are saved as given, and so is every address on a bridged Docker node,
    whose loopback is its own container and where Docker's name for the host
    does not always reach HQPlayer (HQPLAYER_INTEGRATION § "Docker
    Connection Issues")."""
    literal = _literal(host)
    here = _by_loopback() and literal is not None and not literal.is_loopback and is_here(host)
    return LOOPBACK if here else host


def driven() -> Optional[Tuple[str, int]]:
    """The HQPlayer this node drives: the address the person's pick saved
    (user_settings hqplayer.host / hqplayer.port — the Output picker's tap,
    "Add device by address"), read from the process's copy of it; None while
    no pick was ever made. The one answer to "is an HQPlayer chosen": no
    default address stands in for a choice, and with none nothing connects
    (since 2026-11-22; before it the config's 127.0.0.1 was dialled by every
    reader that fell back to it)."""
    from config import settings
    host = settings.hqplayer_host
    return (host, int(settings.hqplayer_port or 4321)) if host else None


def driven_endpoint() -> Optional[Dict[str, Any]]:
    """The registry row of the HQPlayer this node drives, None while none is
    chosen or its first contact has not registered it yet."""
    address = driven()
    return endpoint_by_address(*address) if address else None


def endpoint_by_address(host: str, port: int) -> Optional[Dict[str, Any]]:
    """The row at this address — the alias of it another caller registered
    included: a Desktop the picker met at host.docker.internal is the one
    the scan sees at the LAN address. Where the node shares the host's
    network, this machine's HQPlayer is the loopback's row (B-362): a row
    left at one of the machine's addresses is found only once proven this
    machine's (_proven_here) — never another box's that held the address."""
    if _by_loopback() and is_here(host):
        rows = db_query(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints "
                        "WHERE host IS NOT NULL AND port = %(p)s ORDER BY host <> %(lo)s, host <> %(h)s, id",
                        {"p": port, "lo": LOOPBACK, "h": host})
        return next((dict(r) for r in rows if row_is_here(r)), None)
    rows = db_query(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints WHERE host = %(h)s AND port = %(p)s",
                    {"h": host, "p": port})
    if rows:
        return dict(rows[0])
    key = address_key(host, port)
    if key[0] != "here":
        return None
    for r in db_query(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints "
                      "WHERE host IS NOT NULL AND port = %(p)s ORDER BY id", {"p": port}):
        if address_key(r["host"], r["port"]) == key:
            return dict(r)
    return None


def resolve_endpoint(host: str, port: int) -> Tuple[Optional[Dict[str, Any]], Optional[str], Dict[str, Any]]:
    """Which library answers at this address: the row at the address, if the
    HQPlayer there is still the one the row met (same name and product —
    another box that inherited the address is another library); else the
    row whose last complete sync saw this very library hash (the same
    HQPlayer at a new address); else nothing yet. An HQPlayer 5 has no hash
    (speaks_5): its address is its library's identity, so at a new address
    it is a new library — a row of its own, synced afresh at its first
    import, the old row left with its files until the owner forgets it.
    Returns (row | None, how: 'address' | 'library' | None, facts) — facts =
    what the HQPlayer reported plus the hash (None from a 5), for
    ensure_endpoint to store. Reads only."""
    info = get_info(host, port)
    facts = {"hqp_name": info["name"], "product": info["product"],
             "current_hash": current_hash(host, port, info), "info": info}
    ep = endpoint_by_address(host, port)
    if ep and (ep["hqp_name"] or info["name"]) == info["name"] \
          and (ep["product"] or info["product"]) == info["product"]:
        return ep, "address", facts
    if not facts["current_hash"]:                   # no library, or a 5: nothing to know it by
        return None, None, facts
    rows = db_query(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints "
                    "WHERE library_hash = %(h)s AND library_hash IS NOT NULL ORDER BY id",
                    {"h": facts["current_hash"]})
    if rows:
        return dict(rows[0]), "library", facts
    return None, None, facts


@functools.lru_cache(maxsize=1)
def _this_machine() -> Dict[str, Any]:
    """The machine this node runs on, as it sees it — in Docker the CPU and
    GPU are the host's, the RAM what the VM was given."""
    import hardware_profile
    from desktop.machine_tier import machine_cores
    from desktop.p2p.identity_pow import cpu_label
    hw = hardware_profile.resolve()
    return {"cpu": cpu_label(), "cores": machine_cores(),
            "gpu": hw.accel_name, "ram_gb": round(hw.ram_gb, 1) if hw.ram_gb else None}


def machine_changed() -> None:
    """The profile was resolved again in this process (a launcher's model
    stack attached, ml_stack.attach): the GPU it names is read anew."""
    _this_machine.cache_clear()


# What Desktop 6.2.3 writes for its three-state CUDA box: "1" the fully
# checked box (filters and convolution, observed 2026-10-02), the word
# "convolution" the grayed one (observed 2026-10-03); "0" the clear box.
_CUDA_SETTING = {"0": "off", "1": "full", "convolution": "convolution"}
# Its adaptive output rate is a three-state box too (HQPlayer Desktop manual
# 6.1, §4.2), written as two values — (adaptive_rate, auto_family), each
# state as Desktop 6.2.4 wrote it (observed 2026-10-18) — and named as the
# manual names them; any other pair reads as not known.
_ADAPTIVE_SETTING = {("0", "0"): "not checked", ("1", "0"): "grayed", ("1", "1"): "checked"}


class EngineSettings(NamedTuple):
    read: bool                        # settings.xml was read
    cuda: Optional[str]
    adaptive_rate: Optional[str]      # "not checked", "grayed", "checked"
    alsa_card: Optional[str] = None   # its ALSA output's card by id (`hw:CARD=<id>,…`): HQPlayer's DAC
    cuda_read: bool = True            # the CUDA setting itself was read (an agent's view may say the rest alone)


_NOT_READ = EngineSettings(False, None, None)
_ALSA_CARD = re.compile(r"hw:CARD=([A-Za-z0-9_]{1,15})(?:,DEV=\d{1,2})?")


def local_engine() -> EngineSettings:
    """This machine's HQPlayer's engine settings as it saved them (<engine
    cuda="…" adaptive_rate="…" auto_family="…"/> in its settings.xml):
    CUDA offload and the adaptive output rate. A value other than those
    seen (_CUDA_SETTING, _ADAPTIVE_SETTING) reads as not known (None)
    rather than leaving an older answer standing. Not read at all — no such
    file here, a data folder that is not mounted or not readable, HQPlayer
    rewriting it this very moment — `read` is False. Where a host agent
    records HQPlayer's unit (`./sautium hqplayer`), its file is the agent's
    to read: its view, as its newest HQPlayer answer carried it."""
    import hqp_here
    import host_channel
    if host_channel.available():
        try:
            view = hqp_here.host_view()
        except psycopg2.Error as e:
            # read on the poller's rate check too: a database that does not answer is a file not read
            logger.warning("the host agent's view of HQPlayer not read: %s", e)
            return _NOT_READ
        if hqp_here.controllable(view):
            settings = view.get("settings") or {}
            return _engine_of_view(settings.get("cuda"), settings.get("auto-family"),
                                   settings.get("alsa-device"), settings.get("output"))
    from playback.hqp_diagnostics import local_log_dir
    d = local_log_dir()
    if d is None:
        return _NOT_READ
    path = d / "settings.xml"
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:               # absent, or a drvfs mount that dropped (ENODEV, EIO, ESTALE)
        return _NOT_READ
    return _read_engine(str(path), mtime)


NVIDIA_DRIVER = Path("/proc/driver/nvidia/version")
KERNEL_RELEASE = Path("/proc/sys/kernel/osrelease")
# The host agent's words for "Auto rate family" (host_agent.HQP_SETTINGS)
_ADAPTIVE_OF_VIEW = {"on": "checked", "grayed": "grayed", "off": "not checked"}


@functools.lru_cache(maxsize=4)
def _engine_of_view(cuda: Optional[str], auto_family: Optional[str], device: Optional[str],
                    output: Optional[str]) -> EngineSettings:
    """One object per answer, as _read_engine's per file version: the poller's rate check tells a moved setting
    by identity (HqpBackend._rate_check)."""
    # a view with no CUDA value (the agent did not read it, or an agent older than the key) says the rest
    return EngineSettings(True, _CUDA_SETTING.get(cuda), _ADAPTIVE_OF_VIEW.get(auto_family),
                          device.rsplit("-", 1)[0] if device and output == "alsa" else None, cuda is not None)


def awaits_host_setup() -> bool:
    """A host-agent node whose host has not recorded HQPlayer's unit yet (before `./sautium hqplayer`): its files
    are the agent's to read, and none is read yet."""
    import hqp_here
    import host_channel
    return host_channel.available() and not hqp_here.controllable(hqp_here.host_view())


def nvidia_here() -> bool:
    """Whether this machine may have an NVIDIA GPU, HQPlayer's CUDA
    offload's only kind: on Linux its driver loaded in the kernel (a Docker
    node sees the host's /proc/driver); never on macOS; on Windows not
    known without a driver query, so yes — and so in WSL2's kernel too (a
    Docker Desktop node on Windows), whose GPU is the Windows driver's,
    with no /proc/driver/nvidia."""
    if sys.platform == "darwin":
        return False
    if sys.platform.startswith("linux"):
        try:
            windows = "microsoft" in KERNEL_RELEASE.read_text().lower()
        except OSError:
            windows = False
        return windows or NVIDIA_DRIVER.exists()
    return True


def local_cuda() -> Tuple[bool, Optional[str]]:
    """CUDA offload as this machine's HQPlayer saved it (local_engine):
    (read, value) — not read keeps what is stored (note_info)."""
    engine = local_engine()
    return engine.read and engine.cuda_read, engine.cuda


@functools.lru_cache(maxsize=4)
def _read_engine(path: str, mtime: int) -> EngineSettings:
    """settings.xml read once per version of it (`mtime` keys the cache):
    the HQPlayer screen asks on every open, the poller on every return."""
    try:
        node = ET.parse(path).getroot().find(".//engine")
    except (OSError, ET.ParseError) as e:
        logger.warning("HQPlayer's settings.xml not readable: %s", e)
        return _NOT_READ
    if node is None:
        return EngineSettings(True, None, None)
    alsa = node.find("alsa")
    card = _ALSA_CARD.fullmatch(alsa.get("device") or "") if alsa is not None and node.get("type") == "alsa" else None
    return EngineSettings(True, _CUDA_SETTING.get(node.get("cuda")),
                          _ADAPTIVE_SETTING.get((node.get("adaptive_rate"), node.get("auto_family"))),
                          card.group(1) if card else None)


def note_info(endpoint_id: int, info: Dict[str, str], *, here: bool) -> None:
    """Keep what HQPlayer last reported about itself on its row — on every
    answered <GetInfo/>: the build (`engine`) is what DSP measurements are
    valid for, and an update makes the old ones stale. For an HQPlayer on
    this machine, the machine and the CUDA offload its settings hold — as
    they hold it, a value not known included (local_cuda); for one met
    elsewhere, no machine: the row's hardware is the proof that it is this
    machine's HQPlayer (_proven_here, the restore's fit), never left from a
    time the row was, nor stamped on a row of another HQPlayer — one whose
    name or product is not the one answering (B-362)."""
    facts = {"id": endpoint_id, "version": info.get("version") or None,
             "engine": info.get("engine") or None, "platform": info.get("platform") or None,
             "cuda_read": False, "cuda": None, "cpu": None, "cores": None, "gpu": None,
             "ram_gb": None}
    if here:
        cuda_read, cuda = local_cuda()
        if not cuda_read and not nvidia_here():
            # No NVIDIA GPU here: no offload, whatever a file not read says
            cuda_read, cuda = True, "off"
        facts.update(_this_machine(), cuda_read=cuda_read, cuda=cuda)
    same = ("COALESCE(NULLIF(hqp_name, ''), %(name)s) IS NOT DISTINCT FROM %(name)s "
            "AND COALESCE(NULLIF(product, ''), %(product)s) IS NOT DISTINCT FROM %(product)s")
    hw = {col: (f"CASE WHEN NOT %(here)s THEN NULL WHEN {same} THEN COALESCE(%({key})s{cast}, {col}) "
                f"ELSE {col} END")
          for col, key, cast in (("host_cpu", "cpu", ""), ("host_cores", "cores", "::smallint"),
                                 ("host_gpu", "gpu", ""), ("host_ram_gb", "ram_gb", "::real"))}
    db_execute(f"""
        UPDATE hqp_endpoints
           SET hqp_version = %(version)s, hqp_engine = %(engine)s, hqp_platform = %(platform)s,
               cuda = CASE WHEN %(cuda_read)s THEN %(cuda)s::hqp_cuda ELSE cuda END,
               host_cpu = {hw["host_cpu"]}, host_cores = {hw["host_cores"]},
               host_gpu = {hw["host_gpu"]}, host_ram_gb = {hw["host_ram_gb"]}
         WHERE id = %(id)s
           AND (hqp_version, hqp_engine, hqp_platform, cuda, host_cpu, host_cores, host_gpu, host_ram_gb)
               IS DISTINCT FROM
               (%(version)s, %(engine)s, %(platform)s,
                CASE WHEN %(cuda_read)s THEN %(cuda)s::hqp_cuda ELSE cuda END,
                {hw["host_cpu"]}, {hw["host_cores"]}, {hw["host_gpu"]}, {hw["host_ram_gb"]})
    """, {**facts, "here": here, "name": info.get("name") or None, "product": info.get("product") or None})


def set_cuda(endpoint_id: int, value: Optional[str]) -> None:
    """The owner's answer about CUDA offload, for an HQPlayer whose settings
    this node cannot read (another machine). None = not known."""
    db_execute("UPDATE hqp_endpoints SET cuda = %(v)s::hqp_cuda WHERE id = %(id)s",
               {"v": value, "id": endpoint_id})


def is_embedded(product: Optional[str]) -> bool:
    return "embedded" in (product or "").lower()


def has_own_library(host: str) -> bool:
    """Only an HQPlayer on ANOTHER machine has a library of its own — an
    Embedded box with a disk, a Desktop on a second computer. One on this
    machine, whatever the product, reads the node's own music folder: its
    library IS this catalogue, and importing it brought every album in as
    a copy once (2026-09-27), so it is never synced. Read off the address
    (is_here), as the way files reach it is."""
    return not is_here(host)


def _same_hqplayer(row: Dict[str, Any], facts: Dict[str, Any]) -> bool:
    """The row met the HQPlayer that answered now: the same name and product
    (a row that never heard one matches any)."""
    return ((row["hqp_name"] or facts["hqp_name"]) == facts["hqp_name"]
            and (row["product"] or facts["product"]) == facts["product"])


def _proven_here(row: Dict[str, Any], facts: Optional[Dict[str, Any]] = None) -> bool:
    """The row is this machine's HQPlayer: the hardware note_info stamped on
    it — only ever for an HQPlayer on the node's own machine — is this
    machine's (the restore's test, node_backup._HQP_SAME), and, where an
    HQPlayer answered, the HQPlayer is the one it met. An address proves
    nothing: DHCP may give this machine one an Embedded box held."""
    if row["host_cpu"] is None:
        return False
    machine = _this_machine()
    return ((row["host_cpu"], row["host_cores"], row["host_gpu"])
            == (machine["cpu"], machine["cores"], machine["gpu"])
            and (facts is None or _same_hqplayer(row, facts)))


def row_is_here(row: Dict[str, Any]) -> bool:
    """Is the registry row this machine's HQPlayer — where its address alone
    does not say: on a node sharing the host's network, a row at one of the
    machine's own addresses other than the loopback is only once proven so
    (_proven_here); DHCP may give the machine an address a box's row holds
    (B-362)."""
    if not is_here(row["host"]):
        return False
    literal = _literal(row["host"]) if _by_loopback() else None
    return literal is None or literal.is_loopback or _proven_here(row)


def pick_proven_here(host: str, port: int) -> bool:
    """The saved pick at `host` is this machine's HQPlayer: its own row — the
    row at that very address, never an alias's, never another row's
    hardware — is proven so (_proven_here). A pick with no such row stays
    as it is: an address on an interface now may be a box the pick named
    before the network changed."""
    row = db_query_one(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints WHERE host = %(h)s AND port = %(p)s",
                       {"h": host, "p": port})
    return row is not None and _proven_here(row)


def _settle_here(port: int, facts: Dict[str, Any]) -> List[str]:
    """Where the node reaches this machine's HQPlayer by its loopback, a
    registry row at another of the machine's names is moved to the loopback
    — or folded into the loopback's row of the same HQPlayer — once it is
    proven this machine's HQPlayer, the one answering now (_proven_here);
    a row of another HQPlayer at the loopback has moved on, and gives the
    address up as the mint's does. A row whose hardware or HQPlayer is
    another's is left where it is and said once; one with no hardware
    proves nothing (B-362). Under _here_lock. The names a row was moved
    from."""
    rows = db_query(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints "
                    "WHERE port = %(p)s AND host IS NOT NULL ORDER BY id", {"p": port})
    at_loopback = next((r for r in rows if r["host"] == LOOPBACK), None)
    keep = at_loopback if at_loopback is not None and _same_hqplayer(at_loopback, facts) else None
    moved: List[str] = []
    for r in rows:
        if r["host"] == LOOPBACK or r["host_cpu"] is None or not is_here(r["host"]):
            continue
        if not _proven_here(r, facts):
            if r["id"] not in _unproven_said:
                _unproven_said.add(r["id"])
                logger.warning("HQPlayer endpoint %s at an address of this machine is another HQPlayer "
                               "(%s, %s; %s, %s cores): left where it is", r["id"], r["hqp_name"],
                               r["product"], r["host_cpu"], r["host_cores"])
            continue
        if keep is None:
            with transaction() as cur:
                if at_loopback is not None:
                    cur.execute("UPDATE hqp_endpoints SET host = NULL, port = NULL WHERE id = %s",
                                (at_loopback["id"],))
                cur.execute("UPDATE hqp_endpoints SET host = %s WHERE id = %s", (LOOPBACK, r["id"]))
            logger.info("HQPlayer endpoint %s on this machine is known by its loopback from now on", r["id"])
            _tell_attached(r["id"], *([at_loopback["id"]] if at_loopback is not None else []))
            keep = r
        else:
            keep = _fold(r, keep)
        moved.append(r["host"])
    return moved


# The key of a speed row (uq_hqp_dsp_speed_key) beside its endpoint
_SPEED_KEY = ("hqp_engine", "cuda", "mode", "rate_out", "filter", "shaper", "matrix_profile", "convolution",
              "src_rate", "src_channels")
# Every table that names an endpoint (001's REFERENCES hqp_endpoints)
_ENDPOINT_TABLES = ("hqp_dsp_speed", "hqp_ab_sittings", "hqp_ab_slow_starts", "hqp_dsp_samples",
                    "hqp_benchmark_runs", "album_variants")


def _attached_endpoint_id() -> Optional[int]:
    """The registry row the attached HQPlayer output holds — its samples,
    the Benchmark's run and a Compare by ear sitting write under it."""
    from playback.manager import manager
    b = manager.active
    return b.held_endpoint_id if b is not None and b.id == "hqplayer" else None


def _tell_attached(*ids: int) -> None:
    """The attached output holding one of `ids` looks its row up again."""
    from playback.manager import manager
    b = manager.active
    if b is not None and b.id == "hqplayer" and b.held_endpoint_id in ids:
        b.endpoint_forgotten()


def _fold(row: Dict[str, Any], keep: Dict[str, Any]) -> Dict[str, Any]:
    """One HQPlayer under two registry rows, `row` at another of this
    machine's names and `keep` at its loopback: one row stays — the one the
    attached output holds, else `keep` — at the loopback, everything
    measured or compared on the other re-pointed to it, in one transaction
    that holds both rows first (a sample written meanwhile waits for it),
    and the other removed. Where both hold a speed at one key the newer
    (`last_seen`) stays; a sitting both hold (one start: the same sitting,
    life_merge's key) stays the survivor's. An identity merge, never a
    retention step. Album variants re-point as they are: an HQPlayer on this
    machine has no library of its own (has_own_library). The row that
    stays."""
    held = _attached_endpoint_id()
    stay, go = (row, keep) if held == row["id"] else (keep, row)
    same = " AND ".join(f"s.{c} IS NOT DISTINCT FROM g.{c}" for c in _SPEED_KEY)
    ids = {"stay": stay["id"], "go": go["id"], "lo": LOOPBACK}
    with transaction() as cur:
        cur.execute("SELECT id FROM hqp_endpoints WHERE id IN (%(stay)s, %(go)s) ORDER BY id FOR UPDATE", ids)
        cur.execute(f"DELETE FROM hqp_dsp_speed s USING hqp_dsp_speed g WHERE s.hqp_endpoint_id = %(stay)s "
                    f"AND g.hqp_endpoint_id = %(go)s AND {same} AND s.last_seen < g.last_seen", ids)
        cur.execute(f"DELETE FROM hqp_dsp_speed g USING hqp_dsp_speed s WHERE g.hqp_endpoint_id = %(go)s "
                    f"AND s.hqp_endpoint_id = %(stay)s AND {same}", ids)
        cur.execute("DELETE FROM hqp_ab_sittings g USING hqp_ab_sittings s WHERE g.hqp_endpoint_id = %(go)s "
                    "AND s.hqp_endpoint_id = %(stay)s AND s.started_at = g.started_at", ids)
        for table in _ENDPOINT_TABLES:
            cur.execute(f"UPDATE {table} SET hqp_endpoint_id = %(stay)s WHERE hqp_endpoint_id = %(go)s", ids)
        cur.execute("DELETE FROM hqp_endpoints WHERE id = %(go)s", ids)
        cur.execute("UPDATE hqp_endpoints SET host = %(lo)s WHERE id = %(stay)s", ids)
    logger.info("HQPlayer endpoint %s on this machine folded into endpoint %s", go["id"], stay["id"])
    _tell_attached(stay["id"], go["id"])
    return stay


def ensure_endpoint(host: str, port: int, resolved=None) -> Dict[str, Any]:
    """The endpoint row for the library at this address — moved here when
    the same library answers from a new address, minted when it is new
    (named after what HQPlayer calls itself), the address freed from a row
    another HQPlayer left behind. Stores what the HQPlayer reported.
    `resolved` is a resolve_endpoint answer the caller already holds.
    Where the node reaches this machine's HQPlayer by its loopback, a
    contact at any of its names is the loopback's row (_settle_here; since
    2026-12-10, B-362) — one contact at a time (_here_lock): the scan's
    thread and the attach's both land on it; the pick at a name a row was
    moved from is saved as the loopback with it, on the same proof."""
    ep, how, facts = resolved or resolve_endpoint(host, port)
    if not (_by_loopback() and is_here(host)):
        return _register_at(host, port, ep, how, facts)
    with _here_lock:
        moved = _settle_here(port, facts)
        held = db_query_one(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints WHERE host = %(h)s AND port = %(p)s",
                            {"h": LOOPBACK, "p": port})
        if held is not None and _same_hqplayer(held, facts):
            ep, how = held, "address"
        elif how == "library":
            # read again: the settle may have moved or folded it
            ep = db_query_one(f"SELECT {_ENDPOINT_COLS} FROM hqp_endpoints WHERE id = %(id)s", {"id": ep["id"]})
            how = "library" if ep is not None else None
        else:
            ep, how = None, None
        row = _register_at(LOOPBACK, port, ep, how, facts)
    address = driven()
    if address is not None and address[1] == port and address[0] in moved:
        from routers.settings import _apply_hqplayer_address
        # only over the pick it read: a person's pick since stays his
        if _apply_hqplayer_address(LOOPBACK, None, only_if=address[0]):
            logger.info("the HQPlayer on this machine, picked at %s, is saved as the loopback with its row",
                        address[0])
    return row


def _register_at(host: str, port: int, ep, how, facts) -> Dict[str, Any]:
    """ensure_endpoint's write: the row `ep` (`how` it was found) at
    host:port, or a row minted there."""
    if ep is None or how == "library":
        # the address is this library's now: whoever held it before has moved on
        freed = db_execute("UPDATE hqp_endpoints SET host = NULL, port = NULL "
                           "WHERE host = %(h)s AND port = %(p)s AND id IS DISTINCT FROM %(id)s RETURNING id",
                           {"h": host, "p": port, "id": ep["id"] if ep else None})
        if freed is not None:
            _tell_attached(freed["id"])
    if ep is None:
        # the attach's first contact and a scan can mint the same box at
        # once: the address's partial unique index makes the second a no-op
        row = db_execute("""
            INSERT INTO hqp_endpoints (name, host, port, product, hqp_name)
            VALUES (%(name)s, %(h)s, %(p)s, %(product)s, %(hqp_name)s)
            ON CONFLICT (host, port) WHERE host IS NOT NULL
            DO UPDATE SET product = EXCLUDED.product, hqp_name = EXCLUDED.hqp_name
            RETURNING id
        """, {"name": facts["hqp_name"] or host, "h": host, "p": port, "product": facts["product"],
              "hqp_name": facts["hqp_name"]})
        logger.info("HQPlayer library at %s:%s is new here: endpoint %s %r", host, port, row["id"],
                    facts["hqp_name"] or host)
    else:
        if how == "library":
            logger.info("HQPlayer library %r moved: %s:%s -> %s:%s", ep["name"], ep["host"], ep["port"], host, port)
        # a row minted from an address alone (migration 030) takes the name
        # HQPlayer gives itself the first time it is heard; a row met by an
        # alias of its own address keeps the address it was registered at
        if how == "address":
            host, port = ep["host"], int(ep["port"])
        db_execute("""
            UPDATE hqp_endpoints
               SET host = %(h)s, port = %(p)s, product = %(product)s, hqp_name = %(hqp_name)s,
                   name = CASE WHEN name = host OR name = %(h)s THEN COALESCE(NULLIF(%(hqp_name)s, ''), name)
                               ELSE name END
             WHERE id = %(id)s
        """, {"h": host, "p": port, "product": facts["product"], "hqp_name": facts["hqp_name"],
              "id": ep["id"]})
    ep = endpoint_by_address(host, port)
    # The build its DSP measurements are valid for, from the GetInfo just
    # read: a row minted again after a forget had none, and every listen's
    # sample was dropped until the output reconnected (2026-10-04)
    note_info(ep["id"], facts["info"], here=is_here(host))
    ep["current_hash"] = facts["current_hash"]
    return ep


def register(host: str, port: int) -> Optional[Dict[str, Any]]:
    """The row for an HQPlayer the owner chose or added: every HQPlayer
    picked in the Output picker has one, a Desktop included — a LIBRARY
    only for an Embedded, the sync refuses the rest. This machine's aliases
    (localhost, the Docker host, its LAN address) are one HQPlayer: an own
    address finds the row another alias minted (endpoint_by_address) and
    leaves its address alone. None when the box gave no answer to register
    it by right now — the address is the owner's choice all the same; the
    output's attach registers it on the first contact (request_sync), and
    so does the scan for the configured address. Never on a request's
    thread: two control round-trips against a slow box are seconds."""
    try:
        return ensure_endpoint(host, port)
    except OSError as e:
        # the error says what failed — no answer, or an answer not read; an
        # HQPlayer that answered is never called "not answering" (B-253)
        logger.info("HQPlayer at %s:%s has no endpoint row yet: %s", host, port, e)
        return None


def synced(ep: Dict[str, Any]) -> bool:
    """Has the owner imported this library — a complete sync's time, an
    HQPlayer 5's included (its row holds no hash); in SQL, `last_synced_at IS
    NOT NULL` as such."""
    return ep["last_synced_at"] is not None


def _known_paths(endpoint_id: int) -> Dict[str, int]:
    """hqp_path → row id for everything this endpoint's variants hold."""
    rows = db_query("""
        SELECT f.id, f.hqp_path
        FROM hqp_library_files f
        JOIN album_variants av ON av.id = f.album_variant_id
        WHERE av.hqp_endpoint_id = %(e)s
    """, {"e": endpoint_id})
    return {r["hqp_path"]: r["id"] for r in rows}


def sync(host: str, port: int, *, force: bool = False,
         progress_cb: Optional[Callable] = None,
         cancel_check: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """Bring this endpoint's library into the catalogue: files already known
    are touched (last_seen_at), new ones imported; nothing is removed. A
    library whose hash matches the last complete sync is skipped unless
    `force`, or unless that sync read it under an older LIBRARY_READ_REV;
    an HQPlayer 5's, which has no hash, is read whole every time. A
    cancelled run leaves the old hash and time, so the next sync resumes
    (known paths cost one query). Returns per-step counts."""
    stats: Dict[str, Any] = {"unchanged": False, "refused": None, "library_files": 0,
                             "unsupported": 0, "known": 0, "added": 0, "errors": 0,
                             "unique_tracks": 0, "cancelled": False}
    # a sync is a round of its own: the instant its new copies enter at
    started = datetime.now(timezone.utc)
    resolved = resolve_endpoint(host, port)
    if not has_own_library(host):
        logger.warning("HQPlayer at %s:%s runs on this machine and reads this node's own library; not synced",
                       host, port)
        # Its own row (the Output picker registers every HQPlayer the owner
        # chose) keeps its address; a library row that still names this
        # address met another HQPlayer here and has moved on.
        if resolved[1] != "address":
            db_execute("UPDATE hqp_endpoints SET host = NULL, port = NULL WHERE host = %(h)s AND port = %(p)s",
                       {"h": host, "p": port})
        stats["refused"] = "here"
        return stats
    ep = ensure_endpoint(host, port, resolved)
    current = ep["current_hash"]
    if (not force and current is not None and current == ep["library_hash"]
            and ep["library_read_rev"] >= LIBRARY_READ_REV):
        stats["unchanged"] = True
        return stats
    if progress_cb:
        progress_cb("Reading the HQPlayer library...", stats)
    entries, counts = parse_library(fetch_library(host, port))
    stats["library_files"], stats["unsupported"] = counts["files"], counts["unsupported"]
    known = _known_paths(ep["id"])
    seen_ids = [known[md["file_path"]] for _, md in entries if md["file_path"] in known]
    new = [e for e in entries if e[1]["file_path"] not in known]
    stats["known"] = len(seen_ids)
    if seen_ids:
        # A variant imported before the import stamped raw_title (2026-09-27)
        # takes the library's album tag now — the scan-time title the canon's
        # edition rules read.
        tagged = [(known[md["file_path"]], md["album"]) for _, md in entries
                  if md["file_path"] in known and md.get("album")]
        with transaction() as cur:
            for part in id_batches(seen_ids):
                cur.execute("UPDATE hqp_library_files SET last_seen_at = CURRENT_TIMESTAMP "
                            "WHERE id = ANY(%(ids)s)", {"ids": part})
            for part in id_batches(tagged):
                cur.execute("""
                    UPDATE album_variants av SET raw_title = x.title
                      FROM (SELECT unnest(%(ids)s::int[]) AS id, unnest(%(titles)s::text[]) AS title) x
                      JOIN hqp_library_files hf ON hf.id = x.id
                     WHERE av.id = hf.album_variant_id AND av.raw_title IS NULL
                """, {"ids": [i for i, _ in part], "titles": [t for _, t in part]})
        # A known file's composers as the library names them now: a tag
        # changed under HQPlayer, or a file read before the sync kept them.
        # The tracks whose files changed derive their credits again — every
        # known file's, when the last sync read the library under an older
        # reader: the same composers may stand for others now (rev 2: a
        # comma list's writers).
        with get_db_context() as db:
            lock_credits(db)
            read_now = [{"id": known[md["file_path"]], "c": md["composers"]}
                        for _, md in entries if md["file_path"] in known]
            moved = set()
            for part in id_batches(read_now):
                moved.update(db.execute(text("""
                    UPDATE hqp_library_files hf
                       SET raw_composers = ARRAY(SELECT jsonb_array_elements_text(x.value -> 'c'))
                      FROM jsonb_array_elements(CAST(:rows AS jsonb)) x
                     WHERE hf.id = CAST(x.value ->> 'id' AS int)
                       AND (CAST(:older AS boolean)
                            OR hf.raw_composers IS DISTINCT FROM
                               ARRAY(SELECT jsonb_array_elements_text(x.value -> 'c')))
                    RETURNING hf.track_id::text"""),
                    {"rows": json.dumps(part), "older": ep["library_read_rev"] < LIBRARY_READ_REV}).scalars())
            derive_composers(db, moved)
            db.commit()
    if new:
        sink = FileSink("hqplayer", ep["id"])
        # no lift of the folders' copies while the import decides them
        with folder_stripes(sink, (d for d, _md in new)):
            import_metadata(new, sink=sink, stats=stats, progress_cb=progress_cb,
                            cancel_check=cancel_check, entered_at=started)
        # A copy's arrival is its files' (the Home feed's order inside one
        # round), which media_files' triggers keep for local rips and
        # nothing keeps for a copy here — the moment the node first saw it
        # is its arrival.
        db_execute("""
            UPDATE album_variants av
               SET arrived_at = (SELECT MIN(f.first_seen_at) FROM hqp_library_files f
                                       WHERE f.album_variant_id = av.id)
             WHERE av.location = 'hqplayer' AND av.arrived_at IS NULL
               AND av.hqp_endpoint_id = %(e)s
        """, {"e": ep["id"]})
    if cancel_check and cancel_check():
        stats["cancelled"] = True
        return stats
    # A 6 that told no hash this time keeps the one its library is known by
    # across addresses; a 5 has none to keep
    kept = current is None and not speaks_5(resolved[2]["info"])
    db_execute("UPDATE hqp_endpoints SET library_hash = %(h)s, library_read_rev = %(r)s, "
               "last_synced_at = CURRENT_TIMESTAMP WHERE id = %(e)s",
               {"h": ep["library_hash"] if kept else current, "r": LIBRARY_READ_REV, "e": ep["id"]})
    logger.info("HQPlayer library %r (%s:%s) synced: %s", ep["name"], host, port, stats)
    return stats


def _forget(db, gone: List[int], since: Optional[datetime] = None) -> Dict[str, int]:
    """Remove hqp_library_files rows ``gone`` and what they alone justified:
    the endpoint's variants left without files, albums left with neither a
    variant nor a tracklist, tracks nothing
    refers to (ORPHAN_TRACK_SQL — a track with analysis or a listen stays, as
    it does for a vanished local rip) and, when ``since`` is given, artists minted
    after it that no credit names any more (a cancelled import's raw
    credits; an artist that existed before keeps its bio and similars)."""
    stats = {"forgotten": 0, "orphan_variants": 0, "orphan_albums": 0,
             "orphan_tracks": 0, "orphan_artists": 0}
    lock_credits(db)
    # Each statement below names its set id_batches at a time, and the next
    # starts once the last part of the one before is done: each row's own
    # rule is read against what the whole step before left, as one statement
    # over the whole set reads it.
    rows = []
    for part in id_batches(gone):
        rows += db.execute(text("""
            DELETE FROM hqp_library_files WHERE id = ANY(CAST(:ids AS int[]))
            RETURNING track_id, album_variant_id
        """), {"ids": part}).fetchall()
    stats["forgotten"] = len(rows)
    track_ids = sorted({str(r[0]) for r in rows})
    variant_ids = sorted({r[1] for r in rows})
    if not track_ids:
        return stats
    # the artists an undone import may have minted: read only for one
    credited = set()
    for part in id_batches(track_ids if since is not None else []):
        credited.update(str(r[0]) for r in db.execute(text("""
            SELECT artist_id FROM track_artists WHERE track_id = ANY(CAST(:tids AS uuid[]))
            UNION
            SELECT artist_id FROM track_credits WHERE track_id = ANY(CAST(:tids AS uuid[]))
        """), {"tids": part}))
    album_ids, named = [], set()
    for part in id_batches(variant_ids):
        named.update(db.execute(text("SELECT DISTINCT album_id::text FROM album_variants WHERE id = ANY(:v)"),
                                {"v": part}).scalars())
        album_ids += [str(r[0]) for r in db.execute(text("""
            DELETE FROM album_variants
            WHERE id = ANY(CAST(:vids AS int[])) AND location = 'hqplayer'
              AND NOT EXISTS (SELECT 1 FROM hqp_library_files f
                              WHERE f.album_variant_id = album_variants.id)
            RETURNING album_id
        """), {"vids": part})]
    stats["orphan_variants"] = len(album_ids)
    for part in id_batches(sorted(set(album_ids)) if since is not None else []):
        credited.update(str(r[0]) for r in db.execute(text("""
            SELECT DISTINCT artist_id FROM album_artists WHERE album_id = ANY(CAST(:aids AS uuid[]))
        """), {"aids": part}))
    for part in id_batches(sorted(set(album_ids))):
        stats["orphan_albums"] += db.execute(text(f"""
            DELETE FROM albums al
            WHERE al.id = ANY(CAST(:aids AS uuid[])) AND {ALBUM_HELD_BY_NOTHING.format(al='al')}
        """), {"aids": part}).rowcount
    for part in id_batches(track_ids):
        stats["orphan_tracks"] += db.execute(text(f"""
            DELETE FROM tracks t
            WHERE t.id = ANY(CAST(:tids AS uuid[])) AND {ORPHAN_TRACK_SQL.format(t='t')}
        """), {"tids": part}).rowcount
    name_by_discs(db, named)
    # what this library's copies named is no longer theirs to name: the
    # tracks left keep the composers and the guests their other copies give;
    # an artist that leaves uncredited goes here, or — for an import being
    # undone — with the artists it minted, below
    derive_left(db, track_ids, sweep=since is None)
    if since is not None:
        for part in id_batches(sorted(credited)):
            stats["orphan_artists"] += db.execute(text(f"""
                DELETE FROM artists a
                WHERE a.id = ANY(CAST(:aids AS uuid[])) AND a.created_at >= :since
                  AND {ARTIST_UNCREDITED.format(a='a')}
            """), {"aids": part, "since": since}).rowcount
    return stats


def forget_missing(host: str, port: int) -> Dict[str, Any]:
    """The explicit rescan: rows the library no longer lists go (see
    _forget). An empty answer is refused the way the scanner refuses an
    empty tree: a library being rebuilt on the HQPlayer side lists nothing,
    and every row would read as gone."""
    stats: Dict[str, Any] = {"refused": False, "checked": 0}
    resolved = resolve_endpoint(host, port)
    if not has_own_library(host):
        stats["refused"] = "here"
        return stats
    ep = ensure_endpoint(host, port, resolved)
    entries, _counts = parse_library(fetch_library(host, port))
    listed = {md["file_path"] for _, md in entries}
    if not listed:
        logger.error("HQPlayer library %s:%s answered with no files — nothing forgotten", host, port)
        stats["refused"] = True
        return stats
    known = _known_paths(ep["id"])
    stats["checked"] = len(known)
    gone = [row_id for path, row_id in known.items() if path not in listed]
    if gone:
        with get_db_context() as db:
            stats.update(_forget(db, gone))
            db.commit()
    logger.info("HQPlayer library %r rescan: %s", ep["name"], stats)
    return stats


def forget_endpoint(host: str, port: int, since: Optional[datetime] = None) -> Dict[str, Any]:
    """Everything this endpoint's library put into the catalogue goes (see
    _forget) — the HQPlayer was retired, or an import ran against the wrong
    one. ``since`` also drops the artists that import minted."""
    ep = endpoint_by_address(host, port)
    if ep is None:
        return {"checked": 0}
    return forget_endpoint_id(ep["id"], since)


def forget_endpoint_id(endpoint_id: int, since: Optional[datetime] = None) -> Dict[str, Any]:
    """forget_endpoint by row — an endpoint that no longer answers anywhere
    (a friend's streamer that went home) has no address to name it by. The
    row goes with its rows."""
    known = _known_paths(endpoint_id)
    stats: Dict[str, Any] = {"checked": len(known)}
    if known:
        with get_db_context() as db:
            stats.update(_forget(db, list(known.values()), since))
            db.commit()
    db_execute("DELETE FROM hqp_endpoints WHERE id = %(e)s", {"e": endpoint_id})
    logger.info("HQPlayer library endpoint %s forgotten: %s", endpoint_id, stats)
    return stats


# -- the background job (Settings, the HQPlayer output's attach) ----------------

_job_state: Dict[str, Any] = {
    "running": False,
    "cancel_requested": False,
    "progress": "",
    "stats": None,        # live stats dict while a sync runs
    "result": None,       # final result when done
    "endpoint": None,     # "host:port" of the run
    "mode": None,         # "sync" | "rescan"
}
_job_lock = threading.Lock()


def job_state() -> Dict[str, Any]:
    return dict(_job_state)


def start_job(host: str, port: int, *, force: bool = False, rescan: bool = False) -> bool:
    """Run a sync — or the explicit rescan — in a background thread.
    False when a job is already running."""
    with _job_lock:
        if _job_state["running"]:
            return False
        _job_state.update(running=True, cancel_requested=False, progress="Starting...",
                          stats=None, result=None, endpoint=f"{host}:{port}",
                          mode="rescan" if rescan else "sync")
    threading.Thread(target=_job, args=(host, port, force, rescan), daemon=True,
                     name="hqp-library-sync").start()
    return True


def cancel_job() -> bool:
    if not _job_state["running"]:
        return False
    _job_state["cancel_requested"] = True
    return True


def request_sync(host: str, port: int, *, first: bool) -> None:
    """Event-driven entry for the HQPlayer output: on attach and on every
    return of a restarted HQPlayer, the endpoint is registered if it was
    chosen while off, then the library's hash is compared with the last
    complete sync and a sync runs only when it moved, or when that sync
    read it under an older LIBRARY_READ_REV. A library with no hash to
    compare (an HQPlayer 5, speaks_5) is synced at its link's `first`
    answer alone (HqpBackend._library_check), read whole, as on a person's
    Sync — never at a re-attach or a return, which a missed poll is too (a
    whole read of the library holds the link meanwhile). Only a library
    the owner synced is followed, and only while the box at this address is
    that library still (resolve_endpoint) — the first import of a library is
    always the explicit button, never a side effect of choosing an output
    (an HQPlayer Desktop on this very library would otherwise import its
    39k files behind the owner's back). Off the caller's thread: the
    status poller must not wait on the control port."""
    threading.Thread(target=check_library, args=(host, port), kwargs={"first": first},
                     daemon=True, name="hqp-library-check").start()


def check_library(host: str, port: int, *, first: bool) -> None:
    """request_sync's check, on the thread it runs in."""
    # the first contact of an HQPlayer chosen while it was off registers it;
    # so does every contact with this machine's HQPlayer while its row is at
    # one of the machine's addresses: the loopback's row (B-362)
    ep = endpoint_by_address(host, port)
    if ep is None or (_by_loopback() and ep["host"] != LOOPBACK and is_here(ep["host"])):
        ep = register(host, port)
    if ep is None or not synced(ep):
        return
    try:
        now, _how, facts = resolve_endpoint(host, port)
    except OSError as e:
        logger.warning("HQPlayer library check at %s:%s skipped: %s", host, port, e)
        return
    if now is None or now["id"] != ep["id"]:
        # another HQPlayer at this address (another box, a 5 updated to a 6
        # with another product name): a library the owner imports by Sync
        logger.info("HQPlayer at %s:%s is not the library synced there: not followed", host, port)
        return
    current = facts["current_hash"]
    hashless = current is None and speaks_5(facts["info"])
    if (ep["library_read_rev"] < LIBRARY_READ_REV
            or (current is not None and current != ep["library_hash"])
            or (hashless and first)):
        start_job(host, port)


def _job(host: str, port: int, force: bool, rescan: bool) -> None:
    from routers.settings import notify_library_subscribers
    state = _job_state
    started = datetime.now(timezone.utc)
    try:
        def progress_cb(msg: str, stats: Dict[str, Any]) -> None:
            state["progress"] = msg
            state["stats"] = dict(stats)
            notify_library_subscribers()

        if rescan:
            result = forget_missing(host, port)
            state["progress"] = ("Nothing forgotten: the library answered with no files"
                                 if result["refused"] else
                                 f"Rescan complete: {result['forgotten']} files forgotten")
        else:
            result = sync(host, port, force=force, progress_cb=progress_cb,
                          cancel_check=lambda: state["cancel_requested"])
            if result["refused"]:
                state["progress"] = ("Not synced: an HQPlayer on this machine reads this node's "
                                     "own library — there is nothing to import")
            elif result["unchanged"]:
                state["progress"] = "HQPlayer library unchanged"
            elif result["cancelled"]:
                state["progress"] = "Sync cancelled"
            else:
                if result["added"]:
                    from canon import post_import
                    from db_pool import db_execute
                    post_import.run(state, result, started)
                    result["covers"] = fill_held_album_covers()
                    # Files added to the owned set, as a scan's end says it:
                    # its followers count again (artist kin, This machine's
                    # text embeddings)
                    db_execute("NOTIFY sautium_scan_done")
                state["progress"] = (f"Sync complete: {result['added']} added, "
                                     f"{result['known']} already here")
        state["result"] = result
    except Exception as e:
        logger.error("HQPlayer library job failed: %s", e, exc_info=True)
        state["progress"] = f"Sync failed: {str(e)[:200]}"
        state["result"] = {"error": str(e)}
    finally:
        state["running"] = False
        # what the job imported, a cancelled or failed one's too
        import library_counts
        library_counts.moved()
        try:
            notify_library_subscribers()
        except Exception:
            pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Sync an HQPlayer's library into this node's catalogue")
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=4321)
    ap.add_argument("--force", action="store_true", help="ignore the stored library hash")
    ap.add_argument("--dry-run", action="store_true",
                    help="read the library and report what would be new; write nothing")
    ap.add_argument("--forget-missing", action="store_true",
                    help="the explicit rescan: remove rows the library no longer lists")
    ap.add_argument("--forget-endpoint", action="store_true",
                    help="remove everything this endpoint's library put into the catalogue")
    ap.add_argument("--since", help="with --forget-endpoint: also drop artists minted after this ISO time")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # the address is the operator's own word: its link may dial it meanwhile (HqpLink._may_dial)
    from playback import hqp_link
    with hqp_link.probing(args.host, args.port):
        if args.dry_run:
            ep, how, facts = resolve_endpoint(args.host, args.port)
            found, found_counts = parse_library(fetch_library(args.host, args.port))
            have = _known_paths(ep["id"]) if ep else {}
            fresh = sum(1 for _, md in found if md["file_path"] not in have)
            print(f"endpoint: {ep['name'] + ' (by ' + how + ')' if ep else 'new — ' + (facts['hqp_name'] or args.host)}; "
                  f"library: {found_counts['files']} files ({found_counts['unsupported']} unsupported); "
                  f"known here: {len(have)}; new: {fresh}")
        elif args.forget_missing:
            print(forget_missing(args.host, args.port))
        elif args.forget_endpoint:
            since = datetime.fromisoformat(args.since.replace("Z", "+00:00")) if args.since else None
            print(forget_endpoint(args.host, args.port, since))
        else:
            print(sync(args.host, args.port, force=args.force))
