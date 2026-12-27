""""This node" in the Web UI (PI-NODE-2B §4.4–§4.5): what the Hardware
profile block reads and does on 2A's interfaces.

- The state: what the install carries, the machine's name, the version the
  tree states; the downloaded models' size on a node that runs none.
- The restart: only where a restart policy holds the node, and only after
  the answer has been sent.
- The downloaded models' removal: the owner's act, refused while a model
  can still load.
- The host agent: the release a check offered while the node runs an older
  one, the daily check asked once a day, the notices `update.available` and
  `update.result`.
- The block's words, app-shell.js's own functions under Node: the name
  "Nano", the model switch's row, and every outcome of `check` and `update`
  to its sentence — a refusal's detail (the host's words, an HTML string
  among them) escaped.
On a real PostgreSQL where a row is read; skipped without one.
"""

import json
import re
import os
import shutil
import signal
import subprocess
import sys
import types
from pathlib import Path

import pytest

# These tests move the owner's models switch and read it back from their database
pytestmark = pytest.mark.models_switch

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.pool  # noqa: E402

import hardware_profile  # noqa: E402
import host_channel  # noqa: E402
from tests.test_console_command import console_command_js  # noqa: E402

NODE = shutil.which("node")
SOURCE = (BACKEND / "static" / "app-shell.js").read_text(encoding="utf-8")


def _profile(models: str, name: str = "lite"):
    return hardware_profile.HardwareProfile(
        name=name, source="auto", device="cpu", accel_name=None, accel_memory_gb=4.0,
        ram_gb=4.0, cores=4, models=models)


@pytest.fixture
def db(scratch_dsn, monkeypatch):
    import db_pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE host_requests")
        c.execute("DELETE FROM user_settings")
        yield c
    conn.close()
    pool.closeall()


# -- the state ---------------------------------------------------------------------------------

def test_the_block_reads_what_the_install_carries_and_what_runs(db, tmp_path, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    import claude_code_runner
    import model_cache
    from desktop import updater
    from streaming import service as streaming_service
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    monkeypatch.setattr(settings_router.shutil, "which", lambda name: None)
    monkeypatch.setattr(streaming_service, "demo_runtime", lambda: False)
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    monkeypatch.setattr(model_cache, "store_bytes", lambda: 4_200_000_000)
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("processor\t: 0\nBogoMIPS\t: 108.00\n\nRevision\t: d04170\n"
                       "Model\t\t: Raspberry Pi 5 Model B Rev 1.0\n")
    monkeypatch.setattr(settings_router, "_CPUINFO", str(cpuinfo))
    db.execute("INSERT INTO user_settings (key, value) VALUES ('compute.models', 'false')")
    state = settings_router.get_hardware_profile()
    assert (state["nano"], state["models"], state["restart_required"]) == (True, "off", False)
    assert state["image"] == {"models": True, "assistant_cli": False, "streaming": False}
    assert state["machine"] == "Raspberry Pi 5 Model B Rev 1.0"
    assert state["software"]["version"] == "0.3.0" and "commit" in state["software"]
    assert state["models_cache_bytes"] == 4_200_000_000 and state["restartable"] is True
    # A launcher's model cache is the machine's, not the node's: no size is told, so no Remove is offered
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    assert "models_cache_bytes" not in settings_router.get_hardware_profile()
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    # A node whose models run is told no cache size: nothing there is its owner's to remove
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on", name="standard"))
    monkeypatch.setattr(settings_router, "_CPUINFO", str(tmp_path / "none"))
    state = settings_router.get_hardware_profile()
    assert "models_cache_bytes" not in state and state["machine"] is None
    assert state["restart_required"] is True          # the switch says off: applied at the next start
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("absent"))
    state = settings_router.get_hardware_profile()
    assert state["image"]["models"] is False and state["birth_preset"] is None
    # What the setup made this node at its birth: the models row's words read it
    db.execute("INSERT INTO user_settings (key, value) VALUES ('node.birth_preset', '\"nano\"')")
    assert settings_router.get_hardware_profile()["birth_preset"] == "nano"


def test_the_hardware_answer_says_the_supply_the_share_runs_by_or_a_dip(db, monkeypatch):
    """MORE-BUILD-1: `power` is what the background's share runs by — the
    host's read of what the supply negotiated (this start's, or until it
    comes the last start's, said as kept) — and the first under-voltage; no
    key where neither says anything (a machine that reports no supply and
    never dipped has no row)."""
    from datetime import datetime, timezone
    settings_router = pytest.importorskip("routers.settings")
    import power_watch
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on", name="standard"))
    monkeypatch.setattr(power_watch, "_since", None)
    at = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
    hardware_profile.note_supply_read(None, read_at=at)
    assert "power" not in settings_router.get_hardware_profile()           # a read with no current, no dip
    # the share runs by the kept read until this start's comes (B-302 (a)): the row says its one CPU
    from desktop import machine_tier
    monkeypatch.setattr(machine_tier.os, "sched_getaffinity", lambda pid: {0, 1, 2, 3})
    monkeypatch.setattr(machine_tier, "usable_cores", lambda *a: 4)
    hardware_profile.note_supply_read(3000, usb_high=False, read_at=at, kept=True)
    assert settings_router.get_hardware_profile()["power"] == {
        "max_current_ma": 3000, "usb_high": False, "read_at": "2026-12-06T10:00:00+00:00", "kept": True,
        "undervoltage_since": None, "narrowed": True}
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off", name="standard"))
    assert settings_router.get_hardware_profile()["power"]["narrowed"] is False      # no model work here
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on", name="lite"))
    hardware_profile.note_supply_read(5000, usb_high=True, read_at=at)        # this start's answer
    power = settings_router.get_hardware_profile()["power"]
    assert (power["max_current_ma"], power["kept"], power["narrowed"]) == (5000, False, False)
    monkeypatch.setattr(hardware_profile, "_supply", {"read": None, "dipped": False})   # no agent: the dip alone
    monkeypatch.setattr(power_watch, "_since", "2026-12-08T17:02:00+00:00")
    assert settings_router.get_hardware_profile()["power"] == {
        "max_current_ma": None, "usb_high": None, "read_at": None, "kept": False,
        "undervoltage_since": "2026-12-08T17:02:00+00:00", "narrowed": False}


POWER_DRIVER = r"""
'use strict';
const escapeHtml = s => String(s);
const fmtRelative = iso => (iso ? '2 days ago' : '—');
%(fns)s
const text = html => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
const at = '2026-12-08T17:02:00Z';
const hm = new Date(at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
const out = { hm };
for (const [name, power] of Object.entries({
  none: null,
  good: { max_current_ma: 5000, undervoltage_since: null },
  weak: { max_current_ma: 3000, undervoltage_since: null },
  low: { max_current_ma: 1500, undervoltage_since: at },
  dipped: { max_current_ma: 5000, undervoltage_since: at },
  dipOnly: { max_current_ma: null, undervoltage_since: at },
  narrowed: { max_current_ma: 3000, undervoltage_since: null, narrowed: true },
  keptWeak: { max_current_ma: 3000, undervoltage_since: null, narrowed: true, kept: true, read_at: at },
  keptGood: { max_current_ma: 5000, undervoltage_since: null, kept: true, read_at: at },
})) {
  const html = machinePowerRows(power);
  out[name] = { text: text(html), fault: html.includes('is-fault') };
}
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_power_supply_row_says_the_reads_the_share_runs_by_and_never_that_the_supply_is_fine():
    """MORE-IA-2 § 7 and the design session's words (B-297): the value is the
    amperes, or "Too weak" under 5 A or after a dip; the line says what the
    supply offers — the last start's read said as such until this start's
    comes (review round 1, H2: the share narrows by it) — and whether the
    voltage dipped since Sautium started; never that the supply is fine."""
    fns = "\n".join([_block("const SUPPLY_NEEDED_MA = ", ";\n"), _block("const fmtAmps = ", ";\n"),
                     _block("function supplyWeak(power) {"), _block("function machinePowerRows(power) {")])
    out = json.loads(subprocess.run([NODE, "-e", POWER_DRIVER % {"fns": fns}], capture_output=True, text=True,
                                    timeout=30, check=True).stdout)
    hm = out.pop("hm")
    assert out == {
        "none": {"text": "", "fault": False},
        "good": {"text": "Power supply 5 A This supply offers 5 A. No voltage dip since Sautium started.", "fault": False},
        "weak": {"text": "Power supply Too weak This supply offers 3 A; a Raspberry Pi 5 needs 5 A (27 W). "
                         "No voltage dip since Sautium started.", "fault": True},
        "low": {"text": f"Power supply Too weak This supply offers 1.5 A; a Raspberry Pi 5 needs 5 A (27 W). "
                        f"The voltage dipped at {hm} .", "fault": True},
        "dipped": {"text": f"Power supply Too weak This supply offers 5 A. The voltage dipped at {hm} .", "fault": True},
        "dipOnly": {"text": f"Power supply Too weak The voltage dipped at {hm} .", "fault": True},
        "narrowed": {"text": "Power supply Too weak This supply offers 3 A; a Raspberry Pi 5 needs 5 A (27 W). "
                             "No voltage dip since Sautium started. Background work uses one processor; playback "
                             "and what you ask for are untouched.", "fault": True},
        "keptWeak": {"text": "Power supply Too weak The last start read 3 A, 2 days ago; a Raspberry Pi 5 needs "
                             "5 A (27 W). No voltage dip since Sautium started. Background work uses one "
                             "processor; playback and what you ask for are untouched.", "fault": True},
        "keptGood": {"text": "Power supply 5 A The last start read 5 A, 2 days ago. No voltage dip since Sautium "
                             "started.", "fault": False},
    }


CARRIES, SMALL = 16 * 1024 ** 2, 4 * 1024 ** 2 - 200_000      # KiB: a 16 GB board, a 4 GB one


@pytest.fixture
def machine(monkeypatch):
    """What the machine reads of itself, in a container: its memory and the
    medium under Docker's data root."""
    import claude_code_runner
    from desktop import machine_tier
    facts = {"kib": CARRIES, "medium": "nvme", "docker": True}
    monkeypatch.setattr(machine_tier, "machine_memory_kib", lambda: facts["kib"])
    monkeypatch.setattr(machine_tier, "medium_of", lambda path, sysfs="/sys": facts["medium"])
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    return facts


def test_the_offline_databases_follow_the_machine_and_never_its_models(db, monkeypatch, machine):
    """The owner's of 2026-12-22 (B-556): a Nano was not offered them for fear
    that such a machine cannot carry them — its memory, its memory card —, so
    the rule reads the machine. A strong one is offered them with its models
    off, absent or on their way in; a 4 GB board or a card is not, whatever
    models it runs; one that holds a dump is, whatever it is. One rule for
    the screen's answer, More's tile and the window This machine names."""
    settings_router = pytest.importorskip("routers.settings")

    def offered(models: str = "off") -> bool:
        monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(models))
        hw, answer = settings_router.get_hardware_profile(), settings_router.get_databases()
        assert ("dumps_window" in hw) is answer["offered"]
        assert not {"dumps_held", "dumps_offered"} & set(hw)
        return answer["offered"]

    assert [offered(m) for m in ("off", "absent", "on")] == [True] * 3
    machine["kib"] = SMALL
    assert [offered(m) for m in ("off", "absent", "on")] == [False] * 3
    assert settings_router.get_databases()["obstacle"] == {"kind": "memory", "ram_gb": 3.8}
    machine.update(kib=CARRIES, medium="sd_card")
    assert [offered(m) for m in ("off", "absent", "on")] == [False] * 3
    assert settings_router.get_databases()["obstacle"] == {"kind": "medium", "medium": "a microSD card"}
    # the assistant's status says it beside the disk's budget
    assert settings_router.mb_status()["disk"]["obstacle"] == {"kind": "medium", "medium": "a microSD card"}
    # a load on its way is held: its screen shows the progress
    monkeypatch.setitem(settings_router.lb_job.state, "running", True)
    assert offered() is True
    monkeypatch.setitem(settings_router.lb_job.state, "running", False)
    db.execute("INSERT INTO mb_artist (id, gid, name, sort_name) "
               "VALUES (1, gen_random_uuid(), 'Sade', 'Sade')")
    db.execute("ANALYZE mb_artist")
    try:
        # rows a slice brought are no dump: every node that asks for slices holds some (the box's
        # evening, 2026-11-26: a Nano node's More kept the row) — the full load's marker is the dump
        assert offered() is False
        db.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"20261122\"')")
        assert offered() is True
    finally:
        db.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
        db.execute("DELETE FROM mb_artist")
        db.execute("ANALYZE mb_artist")
    assert offered() is False


@pytest.mark.parametrize("fitted,usable,offered,reads", [
    (8.0, 7.4, True, 8.0), (8.0, 5.9, True, 8.0),       # a graphics chip keeps a part
    (4.0, 3.9, False, 4.0),
    (None, 7.9, True, 7.9), (None, 3.9, False, 3.9),    # a virtual machine that cannot tell
])
def test_a_machines_size_is_the_memory_fitted_not_what_windows_may_use(machine, monkeypatch, fitted, usable,
                                                                       offered, reads):
    """An 8 GB laptop is one, whatever Windows has of it: it is offered the
    databases, as its figures promise."""
    import ctypes

    import dump_common
    from desktop import machine_tier

    def installed(reference):
        if fitted is None:
            return 0
        reference._obj.value = int(fitted * 1024 ** 2)
        return 1

    machine["kib"] = int(usable * 1024 ** 2)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=types.SimpleNamespace(
        GetPhysicallyInstalledSystemMemory=installed)), raising=False)
    assert machine_tier.installed_memory_gib() == pytest.approx(reads, abs=0.01)
    assert dump_common.obstacle() == (None if offered else {"kind": "memory", "ram_gb": reads})
    monkeypatch.delattr(ctypes, "windll")               # Linux, a Mac: the machine's own total
    assert machine_tier.installed_memory_gib() == pytest.approx(usable, abs=0.01)


def test_a_fact_the_machine_cannot_read_is_no_obstacle(machine, monkeypatch):
    """A launcher's medium, a Docker Desktop's virtual disk, a memory no
    reading gives: nothing stands against the databases by them."""
    import dump_common
    import claude_code_runner
    for facts in ({"medium": "unknown"}, {"medium": "usb_disk"}, {"medium": "emmc"}, {"medium": "hard_disk"},
                  {"kib": None}):
        machine.update(kib=CARRIES, medium="nvme")
        machine.update(facts)
        assert dump_common.obstacle() is None, facts
    machine.update(kib=CARRIES, medium="sd_card")
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)     # /etc/hostname is Docker's mount in a container alone
    assert dump_common.obstacle() is None


def test_a_container_reads_the_medium_under_dockers_data_from_the_kernels_tree(tmp_path, monkeypatch):
    """medium_of: the device a file lies on, up to its disk — a partition's,
    or the one under a mapped device —, and that disk's own words, as the
    console setup reads them of lsblk."""
    from desktop import machine_tier
    sysfs = tmp_path / "sys"

    def disk(where: str, name: str, partition: str = "", removable="0", rotational="0", kind=None) -> Path:
        node = sysfs / "devices" / where / "block" / name
        (node / "queue").mkdir(parents=True)
        (node / "removable").write_text(removable + "\n")
        (node / "queue" / "rotational").write_text(rotational + "\n")
        (sysfs / "block").mkdir(exist_ok=True)
        (sysfs / "block" / name).symlink_to(node)
        if kind:
            (node / "device").mkdir()
            (node / "device" / "type").write_text(kind + "\n")
        if not partition:
            return node
        (node / partition).mkdir()
        (node / partition / "partition").write_text("2\n")
        return node / partition

    nodes = {
        "sd_card": disk("platform/soc/mmc0/mmc0:0001", "mmcblk0", "mmcblk0p2", kind="SD"),
        "emmc": disk("platform/soc/mmc1/mmc1:0001", "mmcblk1", "mmcblk1p2", kind="MMC"),
        "usb_stick": disk("platform/xhci/usb1/1-1/host0", "sda", "sda1", removable="1"),
        "usb_disk": disk("platform/xhci/usb2/2-1/host1", "sdb", "sdb1", rotational="1"),
        "nvme": disk("pci0000:00/0000:01:00.0/nvme/nvme0", "nvme0n1", "nvme0n1p2"),
        "ssd": disk("pci0000:00/0000:00:17.0/ata1/host2", "sdc", "sdc2"),
        "unknown": disk("LNXSYSTM:00/MSFT1000:00/host3", "sdd", rotational="1"),       # a VM's virtual disk
    }
    mapped = sysfs / "devices" / "virtual" / "block" / "dm-0"
    (mapped / "queue").mkdir(parents=True)
    (mapped / "slaves").mkdir()
    (mapped / "slaves" / "mmcblk0p2").symlink_to(nodes["sd_card"])
    at = sysfs / "dev" / "block" / "179:2"
    at.parent.mkdir(parents=True)
    monkeypatch.setattr(machine_tier.os, "stat", lambda path, _real=os.stat, **k: (
        type("Stat", (), {"st_dev": os.makedev(179, 2)}) if path == "/etc/hostname" else _real(path, **k)))
    for medium, node in [*nodes.items(), ("sd_card", mapped)]:
        at.unlink(missing_ok=True)
        at.symlink_to(node)
        assert machine_tier.medium_of("/etc/hostname", str(sysfs)) == medium, node
    at.unlink()                                     # an overlay's or a btrfs volume's: no block device named
    assert machine_tier.medium_of("/etc/hostname", str(sysfs)) == "unknown"
    assert machine_tier.medium_of(str(tmp_path / "none"), str(sysfs)) == "unknown"


# -- the restart ---------------------------------------------------------------------------------

def test_the_restart_says_its_wait_only_where_the_models_run_on_the_cpu(db, monkeypatch):
    """The stop waits for an analysis at its seam (B-293): minutes where the
    models run on the CPU, so the hardware answer carries the words the
    restart says there — the console's, from desktop/node_stop — and none on
    an accelerator or where no model runs."""
    settings_router = pytest.importorskip("routers.settings")
    from desktop import node_stop

    def on(device):
        return hardware_profile.HardwareProfile(
            name="lite", source="auto", device=device, accel_name=None, accel_memory_gb=4.0,
            ram_gb=4.0, cores=4, models="on")
    said = {}
    for case, profile in (("cpu", on("cpu")), ("cuda", on("cuda")), ("mps", on("mps")),
                          ("cpu, models off", _profile("off")), ("cpu, no models", _profile("absent"))):
        monkeypatch.setattr(hardware_profile, "resolve", lambda p=profile: p)
        said[case] = settings_router.get_hardware_profile()["stop_wait"]
    assert said == {"cpu": node_stop.ANALYSIS_FINISHES_FIRST, "cuda": None, "mps": None,
                    "cpu, models off": None, "cpu, no models": None}
    assert node_stop.STOP_WAIT_WORDS == "Stopping. " + node_stop.ANALYSIS_FINISHES_FIRST


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_restart_asks_and_tells_its_wait_where_the_answer_carries_one():
    """The page's Restart (and the models switch's restart after it): the
    question and the toast as the restart begins say the wait the hardware
    answer carries; with none, the question's "about a minute" stands."""
    driver = r"""
'use strict';
const escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
const told = [];
const notices = { toast: t => told.push(t) };
const fetch = async () => ({ ok: true, json: async () => ({ restarting: true }) });
%(fn)s
(async () => {
  const out = {};
  for (const [name, wait] of [['cpu', 'If an analysis is running, it first finishes the track it is on: this can '
                                      + 'take a few minutes on this machine.'], ['accelerator', null]]) {
    told.length = 0;
    await restartNode(wait);
    out[name] = { question: restartQuestion(wait).message, toast: told.map(t => t.text) };
  }
  process.stdout.write(JSON.stringify(out));
})();
"""
    fn = _block("function restartQuestion(wait) {") + _block("async function restartNode(wait) {")
    proc = subprocess.run([NODE, "-e", driver % {"fn": fn}], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    wait = "If an analysis is running, it first finishes the track it is on: this can take a few minutes on this machine."
    assert json.loads(proc.stdout) == {
        "cpu": {"question": f"Sautium stops and starts again. Music stops. {wait}",
                "toast": [f"{wait} This page reconnects by itself when it is back."]},
        "accelerator": {"question": "Sautium stops and starts again in about a minute. Music stops.",
                        "toast": ["This page reconnects by itself when it is back."]}}
    # Every restart of the page — Restart, the models switch, a new identity —
    # passes the hardware answer's wait, and the identity's question says it
    assert SOURCE.count("restartNode(hw.stop_wait)") == 3 and "restartNode()" not in SOURCE
    assert "restartQuestion(hw.stop_wait)" in SOURCE
    assert "(hw.stop_wait ? `Music stops. ${escapeHtml(hw.stop_wait)}` : 'Music stops for about a minute.')" in SOURCE


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_updates_question_says_the_stops_wait_where_the_answer_carries_one():
    """The Web UI's Update stops the backend through the host agent, not
    the restart route: its question says the wait the hardware answer
    carries too (review L6), and nothing more with none; and how long
    Sautium is away on this node, where the host's answer says (B-412)."""
    start = SOURCE.index("      'host-update': async el => {")
    action = SOURCE[start:SOURCE.index("\n      },\n", start) + len("\n      },\n")]
    question = _block("function updateAbout(s) {") + _block("function updateQuestion(release, plan) {")
    driver = r"""
'use strict';
const escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
const escapeProfileHtml = escapeHtml;
const fmtBytes = n => (n / 1024 ** 3).toFixed(1) + ' GB';
const asked = [];
const confirmDestructive = async q => { asked.push(q.message); return false; };
let hw = null, host = null;
%(question)s
const ACTIONS = {
%(action)s
};
(async () => {
  for (const plan of [null, { database_bytes: 2 * 1024 ** 3, copy_s: 43, restart_s: 150, measured: false }]) {
    for (const wait of ['If an analysis is running, it first finishes the track it is on: this can take a few '
                        + 'minutes on this machine.', null]) {
      hw = { stop_wait: wait };
      host = { update_plan: plan };
      await ACTIONS['host-update']({ dataset: { release: 'v0.3.8' } });
    }
  }
  process.stdout.write(JSON.stringify(asked));
})();
"""
    proc = subprocess.run([NODE, "-e", driver % {"action": action, "question": question}], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    wait = "If an analysis is running, it first finishes the track it is on: this can take a few minutes on this machine."
    planned = ("The update downloads first; music plays on. Then Sautium stops for about 3 min: it copies its "
               "database (2.0 GB), its way back if v0.3.8 does not start, and starts again on v0.3.8. Music stops "
               "meanwhile.")
    assert json.loads(proc.stdout) == [
        f"Sautium stops for a few minutes and restarts on v0.3.8. Music stops. {wait}",
        "Sautium stops for a few minutes and restarts on v0.3.8. Music stops.",
        f"{planned} {wait}", planned]


def test_a_restart_ends_the_process_only_after_its_answer_and_only_in_the_image(monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    import claude_code_runner
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(settings_router.router)
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    with TestClient(app) as web:
        refused = web.post("/api/settings/restart")
        assert refused.status_code == 409 and "launcher" in refused.json()["detail"] and killed == []
        monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
        answer = web.post("/api/settings/restart")
        assert answer.status_code == 200 and answer.json() == {"restarting": True}
    assert killed == [(os.getpid(), signal.SIGTERM)]


# -- the downloaded models -------------------------------------------------------------------------

def test_the_downloaded_models_are_counted_once_and_removed_by_the_owner_alone(tmp_path, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    import claude_code_runner
    import model_cache
    from fastapi import HTTPException
    hub = tmp_path / "cache" / "huggingface" / "hub"
    blobs = hub / "models--laion--clap" / "blobs"
    blobs.mkdir(parents=True)
    (blobs / "abc").write_bytes(b"w" * 1000)
    snapshot = hub / "models--laion--clap" / "snapshots" / "r1"
    snapshot.mkdir(parents=True)
    (snapshot / "model.safetensors").symlink_to(blobs / "abc")       # the hub's links: not counted twice
    (tmp_path / "cache" / "sautium-ct2" / "madlad").mkdir(parents=True)
    (tmp_path / "cache" / "sautium-ct2" / "madlad" / "model.bin").write_bytes(b"m" * 500)
    kept = tmp_path / "cache" / "sautium" / "yt-dlp"
    kept.mkdir(parents=True)
    (kept / "build").write_bytes(b"not a model")
    monkeypatch.setenv("HF_HOME", str(tmp_path / "cache" / "huggingface"))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    # A launcher reads the machine's caches, every program's: none of it is counted, offered or removed
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    assert model_cache.store_dirs() == [] and model_cache.store_bytes() == 0
    with pytest.raises(HTTPException) as refused:
        settings_router.delete_models_cache()
    assert refused.value.status_code == 409 and (blobs / "abc").exists()
    assert model_cache.remove_store() == 0 and (blobs / "abc").exists()
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    assert model_cache.store_bytes() == 1500

    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on"))
    with pytest.raises(HTTPException) as refused:
        settings_router.delete_models_cache()
    assert refused.value.status_code == 409 and model_cache.store_bytes() == 1500
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    assert settings_router.delete_models_cache() == {"freed_bytes": 1500}
    assert model_cache.store_bytes() == 0 and not (tmp_path / "cache" / "huggingface").exists()
    assert (kept / "build").read_bytes() == b"not a model"           # another cache is not its to take
    assert settings_router.delete_models_cache() == {"freed_bytes": 0}


# -- the host agent ---------------------------------------------------------------------------------

@pytest.fixture
def agent(db, tmp_path, monkeypatch):
    from desktop import updater
    requests = tmp_path / "requests"
    requests.mkdir()
    monkeypatch.setattr(host_channel, "REQUESTS_DIR", requests)
    monkeypatch.setattr(host_channel, "_KEY", b"cd" * 32)
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    return db, requests


def _answered(c, verb, outcome, release=None, detail=""):
    c.execute("""INSERT INTO host_requests (verb, asked_at, outcome, release, detail, answered_at)
                 VALUES (%s, now() - interval '1 minute', %s, %s, %s, now())
                 ON CONFLICT (verb) DO UPDATE SET outcome = EXCLUDED.outcome, release = EXCLUDED.release,
                     detail = EXCLUDED.detail, answered_at = EXCLUDED.answered_at""",
              (verb, outcome, release, detail))


def test_a_release_is_offered_only_while_the_node_runs_an_older_one(agent, monkeypatch):
    host = pytest.importorskip("routers.host")
    c, _ = agent
    assert host.offered_release() is None
    _answered(c, "check", "offered", "v0.3.1")
    offered = host.offered_release()
    assert offered["release"] == "v0.3.1" and offered["since"]
    # The update moved the node: the check's row is unchanged, the offer is over
    from desktop import updater
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 1))
    assert host.offered_release() is None
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    for outcome, release in (("current", "v0.3.0"), ("rewrite", "v0.4.0"), ("offered", "not-a-version")):
        _answered(c, "check", outcome, release)
        assert host.offered_release() is None, outcome
    _answered(c, "check", "offered", "v0.3.1")
    monkeypatch.setattr(host_channel, "_KEY", None)                  # no agent: nothing to offer
    assert host.offered_release() is None


def test_the_node_asks_for_a_check_once_a_day_by_itself(agent, monkeypatch):
    import asyncio
    import serving
    host = pytest.importorskip("routers.host")
    c, requests = agent
    monkeypatch.setattr(serving, "WEB_LISTENING", asyncio.Event())
    # before the server listens (the background pass's first, in the lifespan): its answer
    # would be refused, and the start asks once it listens (review round 3, L1)
    assert host.check_if_due() is False and list(requests.iterdir()) == []
    serving.WEB_LISTENING.set()
    assert host.check_if_due() is True
    assert [p.name for p in requests.iterdir()] == ["check"]
    (requests / "check").unlink()                                    # the agent took it
    assert host.check_if_due() is False and list(requests.iterdir()) == []
    c.execute("UPDATE host_requests SET asked_at = now() - interval '25 hours'")
    assert host.check_if_due() is True
    # A name the request cannot be left under (a folder a container made there): not asked, said, and
    # nothing raised into the node's start or the background pass
    (requests / "check").unlink()
    (requests / "check").mkdir()
    c.execute("UPDATE host_requests SET asked_at = now() - interval '25 hours'")
    assert host.check_if_due() is False
    c.execute("SELECT asked_at < now() - interval '1 day' FROM host_requests WHERE verb = 'check'")
    assert c.fetchone()[0] is True                                   # not recorded as asked
    (requests / "check").rmdir()
    monkeypatch.setattr(host_channel, "_KEY", None)
    assert host.check_if_due() is False


def test_an_offered_release_and_an_updates_end_are_notices(agent, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    c, _ = agent

    def notices() -> dict:
        return {n["key"]: n for n in settings_router._notices_state()["items"]
                if n["key"].startswith("update.")}
    assert notices() == {}
    _answered(c, "check", "offered", "v0.3.1")
    offered = notices()
    assert list(offered) == ["update.available"]
    assert offered["update.available"]["data"] == {"release": "v0.3.1"}
    for outcome, kind in (("updated", "info"), ("undone", "warning")):
        _answered(c, "update", outcome, "v0.3.1")
        result = notices()["update.result"]
        assert (result["kind"], result["data"]["outcome"], result["data"]["release"]) == (
            kind, outcome, "v0.3.1")
        assert result["data"]["running"] == "0.3.0"
    # A report: dropped once the owner has seen it
    assert "update.result" in settings_router._REPORTS
    c.execute("INSERT INTO user_settings (key, value) VALUES ('notice.seen', %s::jsonb)",
              (json.dumps({"update.result": result["since"]}),))
    assert "update.result" not in notices()
    # A refusal is the block's line, never a notice
    _answered(c, "update", "refused", "v0.3.1", "the checkout has local changes")
    assert "update.result" not in notices()


def test_an_update_under_way_is_a_notice_with_its_stage_and_expected_length(agent):
    """B-412: asked and not yet answered, the update is a notice of the
    node's own — the stage the agent told, the release it moves to, the
    one it runs, and how long the node is expected away — which a page keeps
    on screen while the node is away. Its answer ends it."""
    settings_router = pytest.importorskip("routers.settings")
    c, _ = agent

    def notices() -> dict:
        return {n["key"]: n for n in settings_router._notices_state()["items"] if n["key"].startswith("update.")}
    _answered(c, "check", "offered", "v0.3.1")
    c.execute("INSERT INTO host_requests (verb, asked_at) VALUES ('update', now())")
    assert "update.running" not in notices()                 # an agent that tells no stage: the page's old words
    c.execute("UPDATE host_requests SET stage = 'verify', stage_at = now() WHERE verb = 'update'")
    running = notices()["update.running"]
    assert (running["domain"], running["kind"], running["until"]) == ("node", "info", None)
    assert running["data"]["stage"] == "verify"
    c.execute("UPDATE host_requests SET stage = 'stop', stage_at = now() WHERE verb = 'update'")
    again = notices()["update.running"]
    assert again["since"] == running["since"]                # one onset while it lasts: its toast is amended
    data = again["data"]
    assert (data["release"], data["running"], data["stage"], data["size"]) == ("v0.3.1", "0.3.0", "stop", None)
    assert set(data["plan"]) == {"database_bytes", "copy_s", "restart_s", "measured"} and data["since_s"] >= 0
    _answered(c, "update", "updated", "v0.3.1")
    assert "update.running" not in notices() and "update.result" in notices()


# -- links out to the site ----------------------------------------------------------------------------

SITE_DRIVER = r"""
'use strict';
const SITE_URL = 'https://sautium.net';
const location = { origin: 'http://192.0.2.7:8800' };
%(fns)s
console.log(JSON.stringify({
  path: siteLink('/guides/'),
  atlas: outLink('https://sautium.net/hqplayer/filters/sinc-l/'),
  home: outLink('https://sautium.net'),
  anchor: outLink('https://sautium.net/hqplayer/atlas/#engines'),
  other: outLink('https://example.org/post'),
  lookalike: outLink('https://sautium.net.example.org/a'),
  chat: applyInlineMd('[sinc-L](https://sautium.net/hqplayer/filters/sinc-l/) and [a post](https://example.org/post)'),
}));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_an_address_on_the_site_the_app_was_given_leaves_with_the_hint():
    """B-481: the atlas card's link and the assistant's carried no #node=, so the site said Download to the
    owner who came from his node; every address on the site the app draws now leaves with it, any other as given."""
    fns = "\n".join(_block(head) for head in (
        "function siteLink(where) {", "function outLink(url) {", "function outAnchor(url, inner, cls = '') {",
        "function applyInlineMd(s) {"))
    proc = subprocess.run([NODE, "-e", SITE_DRIVER % {"fns": fns}], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    hint = "#node=http%3A%2F%2F192.0.2.7%3A8800"
    assert out["path"] == f"https://sautium.net/guides/{hint}"
    assert out["atlas"] == f"https://sautium.net/hqplayer/filters/sinc-l/{hint}"
    assert out["home"] == f"https://sautium.net{hint}"
    # the site reads the hint only as the whole fragment: an anchor of the address's own stays
    assert out["anchor"] == "https://sautium.net/hqplayer/atlas/#engines"
    assert out["other"] == "https://example.org/post"
    assert out["lookalike"] == "https://sautium.net.example.org/a"
    assert f'href="https://sautium.net/hqplayer/filters/sinc-l/{hint}" target="_blank" rel="noopener noreferrer"' in out["chat"]
    assert 'href="https://example.org/post" target="_blank"' in out["chat"]
    # every place the app draws an address it was given goes through the one rule
    for drawn in ("outLink(url)", "outLink(action.url)", "outAnchor(p.href, ", "outLink(card.link.href)"):
        assert drawn in SOURCE, drawn


# -- the block's words --------------------------------------------------------------------------------

def _block(head: str, end: str = "\n  }\n") -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(end, start) + len(end)]


def _until(head: str, before: str) -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(before, start)]


DRIVER = r"""
'use strict';
const PROFILE_DISPLAY_NAMES = { full: 'Curator', standard: 'Standard', lite: 'Lite' };
const escapeProfileHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const fmtRelative = iso => '2 h ago';
const escapeHtml = escapeProfileHtml;
const SITE_URL = 'https://sautium.net';
const SITE_PATHS = { download: '/download/' };
const location = { origin: 'http://192.0.2.7:8800' };
const window = { Sautium: {}, addEventListener() {} };
const document = { addEventListener() {}, hidden: false };
const notices = { get: () => null };
const NOTICE_COPY = {};
const NOTICE_STATES = { update: () => (notices.get('update.running') ? updateWatch.row() : '') };
%(console)s
window.Sautium.consoleCommand = consoleCommand;
%(fns)s
const text = html => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
const out = { names: [], models: {}, software: {} };
for (const hw of %(profiles)s) out.names.push(hwProfileName(hw));
for (const [name, hw] of Object.entries(%(models)s)) {
  window.Sautium.console = hw.place || null;
  out.models[name] = text(hwModelsRow(hw));
}
for (const [name, c] of Object.entries(%(cases)s)) {
  window.Sautium.console = c.place;
  const html = hwSoftwareRow(c.hw, c.host);
  out.software[name] = { text: text(html), raw: html };
}
out.demo = {};
for (const [name, c] of Object.entries(%(cases)s)) {
  window.Sautium.console = c.place;
  out.demo[name] = text(demoRuntimeMissingHtml());
}
process.stdout.write(JSON.stringify(out));
"""

HW = {"software": {"version": "0.3.0", "commit": "4f2a91c0e7b3"}, "restartable": True}
HAND_SET_ABSENT = ("AI models Off — the AI models do not load in this node's image, which Sautium's compose files "
                   "build with them: build it again as docs/DOCKER.md › Updating a node set up by hand says.")
T0, T1, T2 = "2026-11-19T10:00:00+00:00", "2026-11-19T10:05:00+00:00", "2026-11-19T10:10:00+00:00"


def _host(check=None, update=None, offered=None, available=True) -> dict:
    return {"available": available, "offered": offered,
            "requests": {k: v for k, v in (("check", check), ("update", update)) if v}}


AGENT = {"kind": "agent", "folder": "/home/u/sautium"}
CASES = {
    # B-318: a node with no agent says how it updates by what it is (the word `console`)
    "the Linux file, no agent": {"hw": HW, "host": _host(available=False), "place": {"kind": "linux", "folder": None}},
    "set up by hand": {"hw": HW, "host": _host(available=False), "place": {"kind": "by_hand", "folder": None}},
    "a launcher's": {"hw": {**HW, "restartable": False}, "host": _host(available=False),
                     "place": {"kind": "launcher", "folder": None}},
    "a launcher's copy": {"hw": {**HW, "restartable": False}, "host": _host(available=False),
                          "place": {"kind": "launcher_copy", "folder": None}},
    "not said yet": {"hw": HW, "host": _host(available=False), "place": None},
    "never checked": {"hw": HW, "host": _host()},
    "checking": {"hw": HW, "host": _host(check={"asked_at": T1})},
    "current": {"hw": HW, "host": _host(check={"asked_at": T0, "answered_at": T1, "outcome": "current"})},
    "offered": {"hw": HW, "host": _host(offered="v0.3.1", check={
        "asked_at": T0, "answered_at": T1, "outcome": "offered", "release": "v0.3.1"})},
    "floor": {"hw": HW, "host": _host(check={"asked_at": T0, "answered_at": T1, "outcome": "floor"})},
    "rewrite": {"hw": HW, "host": _host(check={"asked_at": T0, "answered_at": T1, "outcome": "rewrite"})},
    "refused": {"hw": HW, "host": _host(check={"asked_at": T0, "answered_at": T1, "outcome": "refused"})},
    "updating": {"hw": HW, "host": _host(offered="v0.3.1", update={"asked_at": T1}, check={
        "asked_at": T0, "answered_at": T0, "outcome": "offered"})},
    "update refused": {"hw": HW, "host": _host(offered="v0.3.1", check={
        "asked_at": T0, "answered_at": T1, "outcome": "offered"}, update={
        "asked_at": T1, "answered_at": T2, "outcome": "refused",
        "detail": "the checkout has <b>local</b> changes"})},
}


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_profile_says_that_nothing_is_analysed_while_the_models_wait_for_their_switch():
    """After `--preset full` the models are on the machine, off: "Nothing is
    analysed here" read as what the node is for good (B-700)."""
    driver = """
    const settingsGroup = g => g.rows, machinePowerParts = () => ({ rows: '' }), machinePowerRows = () => '';
    const hwProfileRow = () => '', _hwMachineLine = () => 'CPU only', escapeProfileHtml = s => String(s);
    %s
    console.log(JSON.stringify([['absent', true], ['off', true], ['on', false]].map(([models, nano]) =>
      machineHardwareGroup({ models, nano }).replace(/<[^>]*>/g, ' ').replace(/ +/g, ' ').trim())));
    """ % _block("function machineHardwareGroup(hw, sync, host, floor) {")
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert [line.partition("CPU only. ")[2] for line in json.loads(proc.stdout)] == [
        "Nothing is analysed here: sound features arrive from other Sautium nodes.",
        "Nothing is analysed here while the AI models are off: sound features arrive from other Sautium nodes.",
        "Scales analysis, model pre-warm and background load."]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_blocks_rows_say_each_state_in_its_words():
    fns = "\n".join([_block("const hwInstalling = ", ";\n"),
                     *(_block(head) for head in (
                         "function hwProfileName(hw) {",
                         "function hwModelsStageLine(stage) {", "function hwModelsRow(hw) {", "function siteLink(where) {",
                         "function copyButtonHtml(attr, label) {", "function consoleCommandHtml(args) {",
                         "function demoRuntimeMissingHtml() {", "function updateWordsHtml() {", "function hwSoftwareRow(hw, host) {",
                         "function noticeState(name) {")),
                     _until("NOTICE_COPY['update.running'] = ", "/* ---------- end of the update under way")])
    profiles = [{"nano": True, "profile": "lite"}, {"nano": False, "profile": "lite"},
                {"nano": False, "profile": "full"},
                # a launcher's models on their way in, then ready for the next start alone
                {"nano": True, "profile": "lite", "models_coming": True, "restart_required": False,
                 "models_stage": {"phase": "unpacking", "tier": "full"}},
                {"nano": True, "profile": "lite", "models_coming": True, "restart_required": True,
                 "models_stage": {"phase": "done", "attached": False, "tier": "full"}}]
    models = {
        "on": {"models": "on", "models_switch": True, "restart_required": False},
        "off": {"models": "off", "models_switch": False, "restart_required": False},
        "turned on, not restarted": {"models": "off", "models_switch": True, "restart_required": True},
        "absent in an image": {"models": "absent", "restartable": True},
        "absent on a node born Nano": {"models": "absent", "restartable": True, "birth_preset": "nano"},
        "absent on a machine": {"models": "absent", "restartable": False, "place": {"kind": "launcher"}},
        # B-318: a node set up by hand has no console step; its compose file builds the models in
        "absent in a hand-set image": {"models": "absent", "restartable": True,
                                       "place": {"kind": "by_hand", "folder": None}},
        "absent in a hand-set image born Nano": {"models": "absent", "restartable": True, "birth_preset": "nano",
                                                 "place": {"kind": "by_hand", "folder": None}},
        "absent where the agent answered": {"models": "absent", "restartable": True,
                                            "place": {"kind": "agent", "folder": "/home/u/sautium"}},
        # the models' row speaks of the models alone, a Nano node's too (B-556)
        "off on a Nano node": {"models": "off", "models_switch": False, "restart_required": False, "nano": True},
        # B-556: a launcher's first moments, before the stage's first word
        "on their way, nothing said yet": {"models": "absent", "restartable": False, "models_coming": True,
                                           "restart_required": False,
                                           "models_stage": {"phase": "idle", "download_bytes": None, "tier": None}},
    }
    driver = DRIVER % {"fns": fns, "profiles": json.dumps(profiles), "models": json.dumps(models),
                       "cases": json.dumps(CASES), "console": console_command_js()}
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["names"] == ["Nano", "Lite", "Curator",
                            "Nano — until the AI models are installed (then Curator)", "Nano"]
    assert out["models"] == {
        "on": "AI models On Turn off",
        "off": "AI models Off on this machine Turn on",
        "turned on, not restarted": "AI models Off on this machine Turn off On from the next start of Sautium.",
        "absent in an image": ("AI models Off — this install was set up without the models. "
                               "On the machine, run: ./sautium setup --preset full in the folder Sautium was "
                               "installed in"),
        # PI-NODE-2C §18.4: what the node is and why nothing is missing, then how
        "absent on a node born Nano": (
            "AI models Off — this node was set up as Nano, without the AI models: sound features arrive "
            "from other Sautium nodes, and nothing is missing from your library. To analyse music on this "
            "machine instead, run on it: ./sautium setup --preset full in the folder Sautium was installed in "
            "(it downloads about 1 GB, and needs "
            "25 GB of free disk and 8 GB of memory to work well). Then turn the models on here: they download "
            "about 4 GB more."),
        "absent on a machine": "AI models Not available: no AI models exist for this machine.",
        "absent in a hand-set image": HAND_SET_ABSENT,
        "absent in a hand-set image born Nano": HAND_SET_ABSENT,
        # escaped once: the page reads cd … && ./sautium
        "absent where the agent answered": ("AI models Off — this install was set up without the models. "
                                            "On the machine, run: cd /home/u/sautium &amp;&amp; ./sautium setup "
                                            "--preset full"),
        "off on a Nano node": "AI models Off on this machine Turn on",
        "on their way, nothing said yet": "AI models Installing",
    }
    said = {name: case["text"] for name, case in out["software"].items()}
    head = "Sautium 0.3.0"
    assert said == {
        "the Linux file, no agent": (f"{head} Updates come from the host agent; install it: ./sautium in the folder "
                                     "Sautium was installed in Copy"),
        "set up by hand": (f"{head} This node was set up by hand: update it to a signed release as "
                           "docs/DOCKER.md › Updating a node set up by hand says."),
        "a launcher's": (f"{head} Updates: the launcher looks for a new release each time it starts, and its "
                         "Check for Updates button looks now."),
        "a launcher's copy": (f"{head} Updates: the releases on GitHub could not be fetched when Sautium was "
                              "installed here, and none has reached it since. The launcher tries again each time it "
                              "starts, and its Check for Updates button tries now. If neither helps, a newer "
                              "installer from sautium.net brings the newest release."),
        "not said yet": head,
        "never checked": f"{head} Check for updates",
        "checking": f"{head} Checking…",
        "current": f"{head} Check for updates Up to date · checked 2 h ago",
        "offered": f"{head} Update to 0.3.1",
        "floor": f"{head} Check for updates Checked less than an hour ago.",
        "rewrite": (f"{head} Check for updates A newer release cannot be reached from this install. "
                    "A fresh install moves to it."),
        "refused": (f"{head} Check for updates A release offered to this node is not signed by a "
                    "Sautium release key. Nothing was changed."),
        "updating": f"{head} Updating… Sautium will stop and come back.",
        "update refused": (f"{head} Update to 0.3.1 The update did not run: the checkout has "
                           "&lt;b&gt;local&lt;/b&gt; changes"),
    }
    # The demo channel's runtime missing, said by what the node is (B-318)
    demo = {name: out["demo"][name] for name in ("the Linux file, no agent", "set up by hand", "a launcher's",
                                                   "a launcher's copy")}
    assert demo == {
        "the Linux file, no agent": ("This install was set up without the full-length channel's runtime: music "
                                     "beyond your library does not stream here. On the machine, run ./sautium "
                                     "setup --preset full in the folder Sautium was installed in Copy"),
        "set up by hand": ("The full-length channel's runtime is missing from this node's image, which Sautium's "
                           "compose files build with it: music beyond your library does not stream here. Build "
                           "it again as docs/DOCKER.md › Updating a node set up by hand says."),
        "a launcher's": ("The full-length channel's runtime is missing here: music beyond your library does not "
                         "stream until it is back. The launcher fetches it again the next time it starts "
                         "Sautium."),
        "a launcher's copy": ("The full-length channel's runtime is missing here: music beyond your library does "
                              "not stream until it is back. The launcher fetches it again the next time it "
                              "starts Sautium."),
    }
    # The host's own sentence never becomes markup, and no button is offered mid-update
    assert "<b>local</b>" not in out["software"]["update refused"]["raw"]
    # What to copy is the command alone; the site is linked as every site link is, with the node's origin
    assert 'data-copy-text="./sautium"' in out["software"]["the Linux file, no agent"]["raw"]
    assert ('href="https://sautium.net/download/#node=http%3A%2F%2F192.0.2.7%3A8800" rel="noreferrer"'
            in out["software"]["a launcher's copy"]["raw"])
    # Never a pull of main: a node set up by hand is pointed at the signed-release steps, and they exist
    assert "## Updating a node set up by hand" in (REPO / "docs" / "DOCKER.md").read_text(encoding="utf-8")
    assert "<button" not in out["software"]["updating"]["raw"]
    assert 'data-action="host-check" disabled' in out["software"]["checking"]["raw"]
    # The version is what a person reads; the commit is support's and rides in the value's title
    assert "0.3.0" in said["never checked"] and "4f2a91c0e7b3" not in said["never checked"]
    assert 'title="4f2a91c0e7b3"' in out["software"]["never checked"]["raw"]


# -- a small machine's More (PI-NODE-2E §5; the machine's since B-556) ----------------------------

MEMORY = {"kind": "memory", "ram_gb": 3.8}
CARD = {"kind": "medium", "medium": "a microSD card"}
SMALL_ONE = {"offered": False, "obstacle": MEMORY}
HOLDING = {"offered": True, "obstacle": MEMORY}
STRONG = {"offered": True, "obstacle": None}


def _method(head: str) -> str:
    start = SOURCE.index(f"\n    {head}") + 1
    return SOURCE[start:SOURCE.index("\n    },\n", start) + len("\n    }")]


MORE_DRIVER = r"""
'use strict';
let _databases = null, _databasesAsk = null;
const claimFresh = () => () => true;
%(fns)s
const answers = %(answers)s;
let asked = 0;
const fetch = url => {
  if (url !== '/api/settings/databases') throw new Error(url);
  const a = answers[asked++];
  return a === 'fail' ? Promise.reject(new Error('down'))
                      : Promise.resolve({ ok: true, json: () => Promise.resolve(a) });
};
const log = console.log;
console.warn = () => {};
const row = { dimmed: false, classList: { toggle: (name, on) => { if (name !== 'is-not-here') throw new Error(name); row.dimmed = on; } } };
const drawer = { el: { querySelector: sel => {
    if (sel !== '[data-go="more/databases"]') throw new Error(sel); return row; } },
  %(method)s };
(async () => {
  const seen = [];
  await drawer._syncDatabasesTile(false); seen.push([row.dimmed, asked]);   // the drawer's build
  await drawer._syncDatabasesTile(false); seen.push([row.dimmed, asked]);   // the answer shared
  for (let i = 1; i < answers.length; i++) {                                // each open asks again
    const painted = drawer._syncDatabasesTile(true);
    const before = row.dimmed;                                            // drawn from the answer held
    await painted; seen.push([before, row.dimmed, asked]);
  }
  log(JSON.stringify(seen));
})();
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_more_list_dims_offline_databases_where_the_node_does_not_offer_them():
    """On a machine too small for them and holding none the "Offline databases"
    tile is dimmed; on one that holds one, and every other machine, it is not. Read
    from the databases' own answer: once at the drawer's build, shared, and
    again at each open — drawn at once from the answer the page holds, so the
    tile does not blink."""
    fns = "\n".join([_block("async function _fetchDumps() {"), _block("function nodeDatabases(fresh = false) {"),
                     _block("const dumpsOffered = ", ";\n")])
    answers = [SMALL_ONE, HOLDING, STRONG, "fail", SMALL_ONE]
    out = subprocess.run([NODE, "-e", MORE_DRIVER % {
        "fns": fns, "answers": json.dumps(answers),
        "method": _method("async _syncDatabasesTile(fresh) {")}],
        capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        [True, 1], [True, 1],
        [True, False, 2],        # it came to hold a dump
        [False, False, 3],       # a strong machine
        [False, False, 4],       # the ask failed: the answer held stands
        [False, True, 5],
    ]
    # the drawer reads it at its build and at each open; the route stays, with its own words
    at = SOURCE.index("\n  const moreDrawer = {")
    drawer = SOURCE[at:SOURCE.index("\n  };\n", at)]
    assert drawer.count("this._syncDatabasesTile(false);") == 1
    assert drawer.count("this._syncDatabasesTile(true);") == 1
    assert "['databases',        root => renderDatabases(root)]," in SOURCE


WORDS_DRIVER = r"""
'use strict';
let _aiCanonShown = [];
const canonRowHtml = () => '';
const canonPicksHtml = () => '';
const escapeProfileHtml = s => String(s);
%(fns)s
const text = html => html.replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').replace(/&amp;/g, '&').trim();
const canon = { canonization: { available: true, enabled: true, free: true, mb_dump: false, job: {} } };
const out = {};
for (const offered of [true, false]) {
  out[offered] = {
    off: text(mbScopeWords('off', offered)),
    searching: text(mbScopeWords('searching', offered)),
    none: text(mbScopeWords('none', offered)),
    cooldown: mbCooldownWords(12, offered),
    canon: text(_renderAiCanon(canon, offered)).match(/Needs the local.*?(?= Run now)/)[0],
  };
}
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_pointers_to_offline_databases_name_the_network_alone_where_none_is_offered():
    """Discovery's MusicBrainz chip (its three states), the rate-limit line
    and the AI canonization's need: on a machine too small for the databases
    none of them sends the person to a screen that offers nothing."""
    fns = "\n".join(_block(head) for head in (
        "function mbScopeWords(state, offered) {", "function mbCooldownWords(seconds, offered) {",
        "function _renderAiCanon(ai, offered) {"))
    out = subprocess.run([NODE, "-e", WORDS_DRIVER % {"fns": fns}],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    said = json.loads(out.stdout)
    assert all("Offline databases" in words for words in said["true"].values())
    assert said["false"] == {
        "off": ("P2P sharing is off, so this node asks no other node about artists. Turn it on in "
                "More › Network, and it searches the network's catalog nodes."),
        "searching": "Looking for MusicBrainz catalog nodes on the network — give it a minute.",
        "none": "No MusicBrainz catalog nodes are reachable right now.",
        "cooldown": "Network search is rate-limited (shared volunteer nodes) — retry in ~12s.",
        "canon": "Needs the local MusicBrainz catalogue — canonization resolves names against it.",
    }
    # each place asks the one rule, from the answer the page holds
    assert "mbScopeWords(chip.dataset.mbState, dumpsOffered())" in SOURCE
    assert "mbCooldownWords(data.cooldown, dumpsOffered())" in SOURCE
    assert "_renderAiCanon(ai, offered)" in SOURCE and "const offered = dumpsOffered(await databases);" in SOURCE
    assert "if (!dumpsOffered(data)) {" in SOURCE


DUMP_SIZE = {"archive_gb": 8.4, "kept_gb": 26, "needs_gb": 42, "update_gb": 21,
             "catalogue": {"albums": 4_659_347, "recordings": 41_044_428, "artists": 3_048_084}}


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_databases_row_says_the_nodes_own_numbers_before_it_is_downloaded():
    """What it holds, what it keeps and the free room it asks for, as the
    node has them (desktop/dump_sizes.py): the page kept its own, 21 GB kept
    where the tables took 26."""
    fns = (_block("function fmtCompact(n) {") + _block("const DUMP_FAMILIES = {", "\n  };\n")
           + _block("function _dumpFailed(d) {") + _block("function _dumpCancelHTML(family, update) {")
           + _block("function _dumpStopped(copy, d) {") + _block("function _dumpBlockHTML(family, d, w) {"))
    d = {"loaded": False, "cut": False, "catalogue": {}, "update": {}}
    lb = {"archive_gb": 25, "kept_gb": 1, "needs_gb": 37, "update_gb": 37, "catalogue": None}
    stubs = "const escapeProfileHtml = s => s, fmtNum = String, fmtBytes = String, _dumpCheckHTML = () => '';\n"
    out = subprocess.run([NODE, "-e", stubs + fns + "console.log(JSON.stringify([_dumpBlockHTML('mb', %s), "
                          "_dumpBlockHTML('lb', %s)]));" % (json.dumps({**d, "size": DUMP_SIZE}),
                                                            json.dumps({**d, "size": lb}))],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    mb, stats = json.loads(out.stdout)
    assert ("Puts <b>4.7M albums</b> and <b>41M recordings</b> by <b>3M artists</b> next to your library" in mb)
    assert ("Optional · ~26 GB in the database once loaded. Needs ~42 GB free while it installs: the ~8.4 GB archive is "
            "deleted afterwards. A later update needs ~21 GB free while it runs." in mb)
    assert ("Optional · ~1 GB in the database once loaded. Needs ~37 GB free while it installs: the ~25 GB archive is "
            "deleted afterwards." in stats)


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_screen_says_what_in_the_machine_stands_against_the_databases():
    """Reached by its address: the machine's memory or its card, in the words
    of what it is, never a word of Nano, of a profile or of the AI models."""
    fns = _block("function dumpsObstacleWords(o, size) {")
    out = subprocess.run([NODE, "-e", fns + f"const size = {json.dumps(DUMP_SIZE)};"
                          + "console.log(JSON.stringify(%s.map(o => dumpsObstacleWords(o, size))));"
                          % json.dumps([MEMORY, CARD])], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    memory, card = json.loads(out.stdout)
    rest = (" This node settles artist and album names, and listening statistics, from other Sautium nodes' answers "
            "instead.")
    size = ("The MusicBrainz catalogue alone is an 8.4 GB download that takes about 26 GB in the database and hours to "
            "load — more than ")
    assert memory == ("Not offered on this machine: it has 3.8 GB of memory. " + size
                      + "a machine with under 8 GB of memory can carry." + rest)
    assert card == ("Not offered on this machine: its database is on a microSD card. " + size
                    + "a microSD card can carry." + rest)
    # nothing on the databases' side asks the profile, the models or their switch
    screen = "".join(_block(head) for head in ("async function renderDatabases(root) {",
                                               "function nodeDatabases(fresh = false) {",
                                               "function _dumpBlockHTML(family, d, w) {"))
    assert not re.search(r"\bnano\b|models|ml_available|\bprofile\b(?!-)|nodeHardware|_hardware", screen)


def test_a_databases_row_says_a_load_that_was_cut():
    """H5 of PRECHECK-1: an update the computer's end cut left the row at
    "loaded", its old version and no word."""
    fns = (_block("const DUMP_FAMILIES = {", "\n  };\n") + _block("function _dumpFailed(d) {")
           + _block("function fmtBytes(n) {") + _block("function _dumpCancelHTML(family, update) {")
           + _block("function _dumpStopped(copy, d) {") + _block("function _dumpBlockHTML(family, d, w) {"))
    run = {"running": True, "progress": "Loading database… 12%", "pct": 12}
    cases = [{"loaded": True, "cut": False, "update": {}},
             {"loaded": True, "cut": False, "update": {**run, "finishes_cut": True}},
             {"loaded": True, "cut": True, "update": {"error": "Not enough room on the disk"}},
             {"loaded": False, "cut": True, "cut_bytes": 31 * 1024 ** 3,
              "update": {"error": "Not enough room on the disk"}},
             {"loaded": True, "cut": True, "needs_newer": True, "update": {"error": "The newest one needs a newer Sautium"}}]
    cases = [{"size": DUMP_SIZE, "catalogue": {}, **d} for d in cases]
    stubs = ("const escapeProfileHtml = s => s, fmtNum = String, fmtCompact = String,"
             "fmtRelative = String, _dumpCheckHTML = () => '';\n")
    out = subprocess.run([NODE, "-e", stubs + fns + "const cases = %s; console.log(JSON.stringify([...cases.map("
                          "d => _dumpBlockHTML('mb', d)), _dumpBlockHTML('lb', cases[2])]));" % json.dumps(cases)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    whole, going, stopped, first, newer, statistics = json.loads(out.stdout)
    assert "cut short" not in whole
    assert "The last load was cut short; this finishes it." in going and "data-action=\"mb-update\"" not in going
    assert ("The last update was cut short: part of the catalogue is still the older version. Update finishes it."
            in stopped)
    # the statistics change place whole: the older ones answer until then
    assert ("The last update did not finish. The older statistics are still in use. Update finishes it." in statistics
            and "part of the catalogue" not in statistics)
    assert "The last load was cut short. Download finishes it." in first
    assert '<span class="form-value">Cut short · 31.0 GB on the disk</span>' in first and "Not downloaded" not in first
    assert "on the disk</span>" not in stopped
    # its rows take the disk it lacks: they can be deleted
    assert 'data-action="mb-delete"' in first
    # MusicBrainz changed its schema: nothing failed, and no Update would finish it
    assert newer.count("The newest one needs a newer Sautium.") == 1
    assert "Failed" not in newer and "cut short" not in newer


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_databases_row_says_what_a_cancel_left_and_what_goes_on_from_it():
    """B-667. Of the tables it is said as they are: MusicBrainz's change place one by one, the statistics at once."""
    fns = (_block("const DUMP_FAMILIES = {", "\n  };\n") + _block("function _dumpFailed(d) {")
           + _block("function _dumpCheckHTML(d, w) {") + _block("function _dumpCancelHTML(family, update) {")
           + _block("function _dumpStopped(copy, d) {") + _block("function _dumpBlockHTML(family, d, w) {"))
    part = {"stopped": True, "kept_bytes": 26, "cut_bytes": 31}
    held, begun = {"loaded": True, "cut": False}, {"loaded": True, "cut": True, "load_cut": True}
    cases = [("mb", {**part, "cut": True}), ("mb", {**part, "cut": True, "load_cut": True}),
             ("mb", {**part, "kept_bytes": 0, "cut_bytes": None}),
             ("mb", {**part, **held, "auto_update": True, "missing_tables": ["mb_url"]}), ("mb", {**part, **begun}), ("lb", {**part, **begun}),
             ("mb", {"cut": True, "kept_bytes": 26, "cut_bytes": 26}), ("lb", {**held, "kept_bytes": 26}),
             ("mb", {**held, "kept_bytes": 0}), ("lb", {**part, "cut": True, "load_cut": True})]
    cases = [(family, {"size": DUMP_SIZE, "catalogue": {}, "update": {}, **d}) for family, d in cases]
    stubs = ("const escapeProfileHtml = s => s, fmtNum = String, fmtCompact = String, fmtBytes = n => n + ' GB', "
             "fmtRelative = String;\n")
    out = subprocess.run([NODE, "-e", stubs + fns + "console.log(JSON.stringify(%s.map(([f, d]) => _dumpBlockHTML(f, d, "
                          "{ next_check_at: 1 }))));" % json.dumps(cases)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    first, loading, nothing, update, mb, lb, cut, beside, whole, sent = json.loads(out.stdout)

    def buttons(html):
        return re.findall(r'data-action="\w+-(update|kept-delete|delete)">([^<]+)<', html)
    assert ("You stopped the download. 26 GB is kept: Download goes on from there, or starts again if another "
            "version is offered by then." in first)
    assert "Stopped · 31 GB on the disk" in first
    # nothing of the catalogue is here, and what peers' slices brought is not theirs to delete by this
    assert buttons(first) == buttons(cut) == [("update", "Download"), ("kept-delete", "Delete download")]
    assert "You stopped the loading. Download finishes it." in loading
    assert buttons(loading) == [("update", "Download"), ("delete", "Delete catalogue")]
    # the statistics that stand before their first load's end came from other nodes: this deletes none of them
    assert "You stopped the loading. Download finishes it." in sent
    assert buttons(sent) == [("update", "Download"), ("kept-delete", "Delete download")]
    assert "You stopped the download. Download starts it again." in nothing and "Not downloaded" in nothing
    assert buttons(nothing) == [("update", "Download")]
    assert "26 GB is kept: Update goes on from there, or starts again if another version is offered by then." in update
    # nothing says that the night will do what they stopped
    assert "waits until you press Update" in update and "tonight" not in update and "Update fetches them" in update
    assert ("You stopped the loading. Part of the catalogue may still be the older version. Update finishes it." in mb
            and "You stopped the loading. The older statistics are still in use. Update finishes it." in lb)
    for html, delete in ((update, "Delete catalogue"), (beside, "Delete statistics")):
        assert buttons(html) == [("kept-delete", "Delete"), ("update", "Update"), ("delete", delete)]
        assert "Kept download</span>" in html and ">26 GB · <" in html
    assert "Kept download" not in whole and not any("cut short" in html for html in (first, loading, mb, lb))


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_nightly_check_says_each_outcome_the_node_writes():
    fns = _block("const DUMP_CHECK_OUTCOMES = {", "\n  };\n") + _block("function _dumpCheckHTML(d, w) {")
    stubs = "const escapeProfileHtml = s => s, fmtRelative = () => '3 h ago', fmtUntil = String;\n"
    cases = [{"auto_update": True, "loaded": loaded, "last_check": {"at": "2026-12-26T03:00:00Z", "outcome": outcome}}
             for loaded, outcome in ((True, "refused"), (False, "refused"), (True, "current"))]
    out = subprocess.run([NODE, "-e", stubs + fns + "console.log(JSON.stringify([%s.map(d => _dumpCheckHTML(d, null)), "
                          "Object.keys(DUMP_CHECK_OUTCOMES), DUMP_CHECK_OUTCOMES.current]));" % json.dumps(cases)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    (held, none, current), words, newest = json.loads(out.stdout)
    assert "last 3 h ago: the newest one could not be loaded; Update tries it again" in held
    assert "last 3 h ago: the newest one could not be loaded; Download tries it again" in none    # its button's word
    assert f"last 3 h ago: {newest}<" in current
    job = (BACKEND / "dump_job.py").read_text(encoding="utf-8")
    written = set(re.findall(r'_(?:record|note)_check\("(\w+)"', job)) | {"refused", "failed"}
    assert written == set(words)


# -- the trail's three new marks (§4.1) ---------------------------------------------------------

@pytest.fixture
def trail(db, monkeypatch):
    """The guidance rules over an account, with no scan, no notice and no
    output question in the way."""
    settings_router = pytest.importorskip("routers.settings")
    monkeypatch.chdir(BACKEND)                 # main mounts static/ relative to its directory
    import device_auth
    import library_root
    import main  # noqa: F401 — the trail reads its workers' state
    from config import settings
    account = {"yes": True}
    monkeypatch.setattr(device_auth, "account_configured", lambda: account["yes"])
    monkeypatch.setattr(settings_router, "_notices_state", lambda: {"items": []})
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("on", name="standard"))
    monkeypatch.setattr(settings, "sautium_library_roots", "")
    db.execute("INSERT INTO user_settings (key, value) VALUES ('output.type', '\"browser\"')")
    db.execute("""INSERT INTO user_profile (id, email_verified) VALUES (1, FALSE)
                  ON CONFLICT (id) DO UPDATE SET email_verified = FALSE""")

    def tasks() -> list:
        return [t for t in settings_router._guidance_state()["tasks"] if t != "analyse_library"]
    return type("Trail", (), {"tasks": staticmethod(tasks), "db": db, "account": account,
                              "router": settings_router, "settings": settings, "roots": library_root})


def test_an_unverified_email_is_on_the_trail_until_it_is_verified(trail, monkeypatch):
    assert trail.tasks() == ["verify_email"]
    trail.db.execute("UPDATE user_profile SET email_verified = TRUE WHERE id = 1")
    assert trail.tasks() == []                         # a state, never a visit
    assert "verify_email" not in trail.router._GUIDANCE_DISMISSIBLE
    trail.db.execute("UPDATE user_profile SET email_verified = FALSE WHERE id = 1")
    trail.account["yes"] = False                       # no account yet: nothing to verify
    assert trail.tasks() == []


def test_on_a_node_that_runs_no_model_the_email_leads_the_trail(trail, monkeypatch, tmp_path):
    trail.db.execute("DELETE FROM user_settings WHERE key = 'output.type'")
    assert trail.tasks() == ["audio_output", "verify_email"]
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    assert trail.tasks() == ["verify_email", "audio_output"]


def test_a_node_that_picks_its_folder_is_led_to_choose_one(trail, monkeypatch, tmp_path):
    trail.db.execute("UPDATE user_profile SET email_verified = TRUE WHERE id = 1")
    monkeypatch.setattr(trail.settings, "sautium_library_roots", str(tmp_path))
    monkeypatch.setattr(trail.settings, "music_library_path", "")
    trail.db.execute("TRUNCATE library_folders")
    library_root_mod = pytest.importorskip("library_root")
    library_root_mod.invalidate()
    assert trail.tasks() == ["music_folder"]
    (tmp_path / "Music").mkdir()
    import library_root
    library_root.add(str(tmp_path / "Music"))
    try:
        assert trail.tasks() == []                     # cleared by the first folder
    finally:
        trail.db.execute("TRUNCATE library_folders")
        library_root.invalidate()
    assert "music_folder" not in trail.router._GUIDANCE_DISMISSIBLE


def test_a_stopped_listener_leads_the_trail_to_its_restart_until_the_restart(trail, monkeypatch):
    """B-379: a listener stopped until a restart asks the restart of the
    owner, which no page opened later would tell him: the trail leads to it
    while the process's record holds a stop — a state the restart ends, never
    a visit."""
    import db_pool
    monkeypatch.setattr(db_pool, "_stopped_hooks", [])
    trail.db.execute("UPDATE user_profile SET email_verified = TRUE WHERE id = 1")
    assert trail.tasks() == []
    db_pool.listen_stopped("album-credits-listen", ["sautium_album_credits"], RuntimeError("a bug"))
    assert trail.tasks() == ["listen_stopped"]
    assert "listen_stopped" not in trail.router._GUIDANCE_DISMISSIBLE
    monkeypatch.setattr(db_pool, "_stopped", {})        # the restart: a process with none
    assert trail.tasks() == []


def test_the_trail_says_which_of_its_tasks_are_faults(trail, monkeypatch):
    """A task's severity is the node's to say beside the task (the owner's
    word of 2026-12-11): a fault — a stopped listener — is named in the
    answer's `faults`, a step to take is not, and the restart takes the
    fault away and leaves the step."""
    import db_pool
    monkeypatch.setattr(db_pool, "_stopped_hooks", [])
    monkeypatch.setattr(trail.router, "_tell_library_streams", lambda kind: None)
    answer = lambda: {k: v for k, v in trail.router._GuidanceTrail().compute().items() if k in ("tasks", "faults")}
    trail.db.execute("UPDATE user_profile SET email_verified = TRUE WHERE id = 1")
    trail.db.execute("INSERT INTO user_settings (key, value) VALUES ('node.birth_preset', '\"nano\"')")
    tasks = lambda a: [t for t in a["tasks"] if t != "analyse_library"]
    first = answer()
    assert tasks(first) == ["this_node"] and first["faults"] == []
    db_pool.listen_stopped("album-credits-listen", ["sautium_album_credits"], RuntimeError("a bug"))
    both = answer()
    assert tasks(both) == ["this_node", "listen_stopped"] and both["faults"] == ["listen_stopped"]
    monkeypatch.setattr(db_pool, "_stopped", {})        # the restart
    after = answer()
    assert tasks(after) == ["this_node"] and after["faults"] == []


def test_a_node_born_with_a_preset_is_shown_its_block_once(trail):
    trail.db.execute("UPDATE user_profile SET email_verified = TRUE WHERE id = 1")
    assert trail.tasks() == []                         # born with none: nothing to show
    trail.db.execute("INSERT INTO user_settings (key, value) VALUES ('node.birth_preset', '\"nano\"')")
    assert trail.tasks() == ["this_node"]
    assert trail.router.post_guidance_seen("this_node")["tasks"] is not None
    assert trail.tasks() == []                         # the visit retires it, for good


@pytest.fixture
def accounts(trail, monkeypatch):
    """The trail over a library its scans fill, the two listening accounts as
    this process holds them: `own(where)` gives the owner one more track,
    `scan` is main's own state."""
    import uuid
    import lastfm_auth
    import listenbrainz_auth
    import listenbrainz_history
    import main
    cur = trail.db
    cur.execute("TRUNCATE media_files, hqp_library_files, album_variants, tracks CASCADE")
    cur.execute("UPDATE user_profile SET email_verified = TRUE WHERE id = 1")
    monkeypatch.setattr(lastfm_auth, "_account", {"username": None, "sk": None, "ticket": None})
    monkeypatch.setattr(lastfm_auth, "_last_error", None)
    monkeypatch.setattr(lastfm_auth, "_notify", lambda: None)
    monkeypatch.setattr(listenbrainz_auth, "_held", False)
    monkeypatch.setattr(listenbrainz_history, "stop", lambda close=False: None)
    monkeypatch.setitem(main._scan_state, "running", False)
    monkeypatch.setitem(main._enrich_state, "running", False)

    def own(where="here"):
        track, album = str(uuid.uuid4()), str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Pearls')", (track,))
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Love Deluxe')", (album,))
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                    (album, f"/music/{album}"))
        variant = cur.fetchone()[0]
        table, path = (("media_files", "file_path") if where == "here" else ("hqp_library_files", "hqp_path"))
        cur.execute(f"INSERT INTO {table} (track_id, album_variant_id, {path}, duration_seconds) "
                    "VALUES (%s, %s, %s, 200)", (track, variant, f"/music/{album}/01.flac"))

    def scanned():
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('library.last_scan_at', "
                    "'\"2026-12-22T10:00:00+00:00\"') ON CONFLICT (key) DO NOTHING")
    trail.own, trail.scanned, trail.scan = own, scanned, main._scan_state
    trail.lastfm, trail.listenbrainz = lastfm_auth, listenbrainz_auth
    yield trail
    cur.execute("TRUNCATE media_files, hqp_library_files, album_variants, tracks CASCADE")


def _seen(trail):
    trail.db.execute("SELECT value FROM user_settings WHERE key = 'guidance.listening_accounts_seen'")
    row = trail.db.fetchone()
    return row and row[0]


def test_the_listening_accounts_are_said_once_the_first_scan_brought_music(accounts):
    """B-550: Last.fm and ListenBrainz left the launcher's setup, and the
    trail says where they connect — to an owner with music, once his first
    scan is over; a rescan takes nothing away."""
    assert accounts.tasks() == []                      # nothing owned
    accounts.scanned()
    assert accounts.tasks() == []                      # a scan that found nothing
    accounts.db.execute("DELETE FROM user_settings WHERE key = 'library.last_scan_at'")
    accounts.scan["running"] = True
    accounts.own()
    assert accounts.tasks() == []                      # the first scan is still bringing it
    accounts.scan["running"] = False                   # it ended (or was cancelled past its first files)
    assert accounts.tasks() == ["listening_accounts"]
    accounts.scanned()
    accounts.scan["running"] = True
    assert accounts.tasks() == ["listening_accounts"]  # a rescan
    # the setup's own steps stand before it, the email's late place after it
    accounts.db.execute("INSERT INTO user_settings (key, value) VALUES ('node.birth_preset', '\"nano\"')")
    accounts.db.execute("DELETE FROM user_settings WHERE key = 'output.type'")
    accounts.db.execute("UPDATE user_profile SET email_verified = FALSE WHERE id = 1")
    assert accounts.tasks() == ["this_node", "audio_output", "listening_accounts", "verify_email"]


def test_the_listening_accounts_are_said_to_the_owner_of_an_imported_hqplayer_library(accounts):
    accounts.own("in HQPlayer's library")
    assert accounts.tasks() == ["listening_accounts"]


def test_the_block_shown_retires_the_listening_accounts_for_good(accounts):
    accounts.own()
    assert accounts.tasks() == ["listening_accounts"]
    accounts.router.post_guidance_seen("listening_accounts")
    assert accounts.tasks() == [] and _seen(accounts) is True
    # nor does an account connected later and disconnected light it again
    accounts.listenbrainz.connect("a-token", "Listener", False)
    pytest.importorskip("routers.profile")._disconnect_listenbrainz()
    assert accounts.listenbrainz.held() is False and accounts.tasks() == []


def test_either_listening_account_ends_the_trail_and_its_end_never_lights_it(accounts, monkeypatch):
    """An owner who connected before the trail existed was never shown it:
    his disconnection, made at the block itself, is no reason to lead him
    there; nor is a Last.fm session that ended, whose row says so."""
    profile = pytest.importorskip("routers.profile")
    accounts.own()
    accounts.lastfm.persist("listener", "sk", "v1.ticket")
    assert accounts.tasks() == []
    accounts.lastfm.session_rejected()
    assert accounts.lastfm.held() is None and accounts.tasks() == []
    accounts.lastfm._account.update(username=None)     # a node Last.fm was never connected on
    assert accounts.tasks() == ["listening_accounts"] and _seen(accounts) is None
    accounts.listenbrainz.connect("a-token", "Listener", False)
    assert accounts.tasks() == [] and _seen(accounts) is None
    # retired before the account goes: no reading between the two finds neither
    order, forget = [], accounts.listenbrainz.disconnect
    monkeypatch.setattr(accounts.listenbrainz, "disconnect", lambda: (order.append(_seen(accounts)), forget()))
    profile._disconnect_listenbrainz()
    assert order == [True] and accounts.listenbrainz.held() is False
    assert accounts.tasks() == [] and _seen(accounts) is True


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_row_several_tasks_pass_through_is_marked_for_any_of_them():
    driver = r"""
'use strict';
const els = %s.map(g => ({ dataset: { guide: g }, on: false, hasAttribute: () => false,
                           classList: { toggle(c, on) { if (c === 'is-guided') this.el.on = on; } } }));
els.forEach(el => { el.classList.el = el; });
const document = { querySelectorAll: () => els };
const detached = [];
const attachGuidePuck = () => {}, detachGuidePuck = (t) => { detached.push(t.name); _guidePucks.delete(t); };
// a control drawn again in place left its puck with the old element: the next paint takes it away; a screen left
// takes its own with it at once (B-586: its observers fired on a page the control was no longer in)
const _guidePucks = new Map([[{ name: 'gone', isConnected: false }, {}], [{ name: 'here', isConnected: true }, {}]]);
%s
const out = {};
for (const tasks of [[], ['verify_email'], ['this_node'], ['music_folder'], ['support_request']]) {
  guide._apply(tasks);
  out[tasks.join() || 'none'] = els.map(el => el.on);
}
out.detached = detached.filter(n => n !== undefined);
process.stdout.write(JSON.stringify(out));
"""
    start = SOURCE.index("\n  const guide = {") + 1
    guide = SOURCE[start:SOURCE.index("\n  };\n", start) + len("\n  };\n")]
    marks = ["*", "verify_email this_node", "analyse_library music_folder", "verify_email"]
    proc = subprocess.run([NODE, "-e", driver % (json.dumps(marks), guide)],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "none": [False, False, False, False],
        "verify_email": [True, True, False, True],
        "this_node": [True, True, False, False],
        "music_folder": [True, False, True, False],
        "support_request": [True, False, False, False],
        "detached": ["gone"]}
    # The drawer's tiles and the controls carry the marks: Profile the email
    # and the listening accounts (test_listening_accounts_trail_js.py), This
    # machine the preset's block and the update, Library its folder
    assert re.search(r"\['profile',\s*'more/profile',\s*ICON_PROFILE,\s*'Profile',\s*"
                     r"'verify_email listening_accounts'\]", SOURCE)
    assert re.search(r"\['machine',\s*'more/machine',\s*ICON_MACHINE,\s*'This machine',\s*"
                     r"'this_node update listen_stopped'\]", SOURCE)
    assert re.search(r"\['library',\s*'more/library',\s*ICON_LIBRARY,\s*'Library',\s*'music_folder analyse_library'\]",
                     SOURCE)
    assert 'data-action="add-folder" data-guide="music_folder"' in SOURCE
    assert "settingsGroup({ label: 'Hardware', cardAttrs: 'data-guide=\"this_node\"'" in SOURCE
    assert SOURCE.count('data-row="email" data-guide="verify_email"') == 2
    assert "\n    mountRoute();\n    guide.drop();\n" in SOURCE


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_fault_s_mark_is_red_and_wins_a_mark_it_shares_with_guidance():
    """The owner's word of 2026-12-11: a dot that comes from an error is red,
    and an item carrying both an amber step and a red fault shows one dot,
    red — at every level of the trail. Red alone, amber alone, both, and the
    restart that takes the red away and leaves an unrelated amber."""
    driver = r"""
'use strict';
const classes = () => { const cls = new Set(); return { cls, classList: { toggle(c, on) { on ? cls.add(c) : cls.delete(c); } } }; };
const els = %s.map(([g, scroll]) => ({ dataset: { guide: g }, hasAttribute: a => scroll && a === 'data-guide-scroll',
                                        ...classes() }));
const document = { querySelectorAll: () => els };
// a fault's control past the fold: its puck, on a rail outside it, is red too
const _guidePucks = new Map();
const attachGuidePuck = t => { if (!_guidePucks.has(t)) _guidePucks.set(t, { rail: classes() }); };
const detachGuidePuck = t => { _guidePucks.delete(t); };
const libraryWake = { onEvent() {} };
%s
const out = {};
const mark = el => el.cls.has('is-guided-fault') ? 'red' : el.cls.has('is-guided') ? 'amber' : '';
const puck = el => !_guidePucks.has(el) ? '' : _guidePucks.get(el).rail.cls.has('is-fault') ? 'red' : 'amber';
for (const [name, answer] of [
    ['red alone', { tasks: ['listen_stopped'], faults: ['listen_stopped'], seq: 1, run: 'r' }],
    ['amber alone', { tasks: ['update'], faults: [], seq: 2, run: 'r' }],
    ['both', { tasks: ['update', 'listen_stopped'], faults: ['listen_stopped'], seq: 3, run: 'r' }],
    ['the restart', { tasks: ['update'], faults: [], seq: 1, run: 'r2' }]]) {
  guide._take(answer);
  out[name] = [...els.map(mark), els.slice(-2).map(puck).join('/')];
}
process.stdout.write(JSON.stringify(out));
"""
    start = SOURCE.index("\n  const guide = {") + 1
    guide = SOURCE[start:SOURCE.index("\n  };\n", start) + len("\n  };\n")]
    # the More tab, the This machine tile, Restart Sautium, Profile's Update;
    # then a fault's control and a step's control, each past the fold (a puck)
    marks = [["*"], ["this_node update listen_stopped"], ["listen_stopped"], ["update"],
             ["listen_stopped", True], ["update", True]]
    proc = subprocess.run([NODE, "-e", driver % (json.dumps(marks), guide)],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "red alone": ["red", "red", "red", "", "red", "", "red/"],
        "amber alone": ["amber", "amber", "", "amber", "", "amber", "/amber"],
        "both": ["red", "red", "red", "amber", "red", "amber", "red/amber"],
        "the restart": ["amber", "amber", "", "amber", "", "amber", "/amber"]}
    # One dot, red: every host the stylesheet gives an amber dot or border
    # has the fault's, in the token a fault's state is said in, after the
    # amber rules (equal or higher specificity, so it wins); no new colour
    css = (BACKEND / "static" / "style.css").read_text(encoding="utf-8")
    assert ".form-value.is-fault { color: var(--color-negative); }" in css
    start = css.index(".nav-tab.is-guided-fault::after,")
    dot = css[start:css.index("}", start)]
    assert dot.rstrip().endswith("background: var(--color-negative);")
    border_at = css.index(".btn-secondary.is-guided-fault,")
    border = css[border_at:css.index("}", border_at)]
    assert border.rstrip().endswith("border-color: var(--color-negative);")
    dots = set(re.findall(r"(\.[\w.-]+?)\.is-guided( \.more-label)?::after", css))
    borders = {m.group(1) for m in re.finditer(r"(\.[\w.-]+?)\.is-guided \{[^}]*border-color: var\(--color-amber\)", css)}
    assert len(dots) >= 8 and borders == {".btn-secondary", ".hqp-chip-btn"}
    for host, label in dots:
        amber = [m.start() for m in re.finditer(re.escape(host) + r"\.is-guided" + re.escape(label) + "::after", css)]
        assert max(amber) < start, host
        assert host + ".is-guided-fault" + label + "::after" in dot, host
    for host in borders:
        assert host + ".is-guided-fault" in border, host
    assert ".guide-rail.is-fault .guide-puck {\n  color: var(--color-negative);\n  border-color: var(--color-negative);" in css


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_this_machine_reads_the_node_at_its_words_and_draws_only_a_change():
    """A wake of the Library stream is also a scan's progress, several a
    second: on This machine it costs the sharing state's read alone (for
    Background work), no read of the node or the host, and no redraw. The
    stream's words read both: `host` (a request asked or answered: an
    update's end), `stream` (a new connection: the node restarted — the
    version and the models' state are that run's), `quiet` (the row's "Quiet
    now"), `listeners` (a listener stopped until a restart: its line; the
    restart's `stream` reads the empty state). A read that failed draws nothing; the next word reads again. Each
    group is drawn only where its words changed (MORE-IA-2 § 0.4.1)."""
    driver = r"""
'use strict';
const calls = [];
let hw = %(hw)s, host = %(host)s, failing = false;
const fetch = async url => {
  calls.push(url);
  if (failing && url !== '/api/host') return { ok: false, json: async () => ({}) };
  return { ok: true, json: async () => JSON.parse(JSON.stringify(url === '/api/host' ? host : hw)) };
};
const _fetchSyncState = async () => { calls.push('/api/settings/sync'); return { p2p_enabled: false }; };
const _fresh = new Map();
const claimFresh = key => { const n = (_fresh.get(key) || 0) + 1; _fresh.set(key, n); return () => _fresh.get(key) === n; };
const holders = {};
let draws = 0;
const body = { querySelector: sel => {
  const g = sel.match(/data-machine-group="(\w+)"/)[1];
  return holders[g] || (holders[g] = { set innerHTML(v) { draws += 1; this.html = v; }, get innerHTML() { return this.html; } });
} };
const html = () => Object.values(holders).map(h => h.html).join('|');
const sectionFrame = () => body, paintBody = () => {};
const document = { contains: () => true, addEventListener() {}, removeEventListener() {} };
// the captions' clocks are test_machine_power_js's
const machineClock = () => ({ set() {}, holds: () => false, follow() {}, stop() {} });
let wake = null;
const words = {};
const libraryWake = { on(fn) { wake = fn; return { abort() {} }; },
                      onEvent(name, fn) { words[name] = fn; return { abort() {} }; } };
const hqpHere = { watch: () => ({ abort() {} }), read() {} };
const window = { addEventListener() {}, removeEventListener() {} };
const notices = { get: () => null };
const guide = { paint() {}, seen() {} };
const settingsGroup = ({ label, rows = '' }) => `${label}:${rows}`;
const machineSautiumGroup = (h, o) => `sautium:${h.software.version}:${o.run}:${(h.listeners_stopped || []).length}`;
const machineHardwareGroup = () => 'hardware', machineHqpGroup = () => '', machineDumpWindowRow = () => '';
const machineBackgroundGroup = () => 'background', machineDiskGroup = () => '';
const hwModelsRow = h => `models:${h.models}`, hwModelsKeptRow = () => '', hwQuietRow = h => `quiet:${JSON.stringify(h.quiet)}`;
const MACHINE_GROUPS = ['sautium', 'hardware', 'hqplayer', 'models', 'quiet', 'background', 'disk'];
%(subs)s
%(fn)s
const settle = () => new Promise(r => setTimeout(r, 0));
(async () => {
  const out = [];
  const step = async (label, act) => {
    calls.length = 0; const before = draws;
    await act(); await settle(); await settle();
    out.push([label, calls.slice().sort(), draws - before, html().includes('sautium:' + hw.software.version + ':' + host.run),
              html().includes('models:' + hw.models)]);
  };
  await step('first', () => renderMachine({}));
  await step('a scan ticks', () => wake());
  await step('a scan ticks again', () => wake());
  host = { ...host, requests: { update: { outcome: 'updated', release: 'v0.3.1' } } };
  hw = { ...hw, software: { version: '0.3.1', commit: 'bbbb' } };
  await step('an update ended', () => words.host());
  host = { ...host, run: 'second' };
  hw = { ...hw, models: 'on' };
  failing = true;                       // the new run answers the host's side before its own state
  await step('restarted, its state not read yet', () => words.stream());
  failing = false;
  await step('the node restarted', () => words.stream());
  await step('nothing moved', () => words.host());
  hw = { ...hw, quiet: { on: true, now: true } };
  await step('the quiet hours began', () => words.quiet());
  hw = { ...hw, listeners_stopped: [{ name: 'chat-sse-listener' }] };
  await step('a listener stopped', () => words.listeners());
  hw = { ...hw, listeners_stopped: [], software: { version: '0.3.2', commit: 'cccc' } };
  await step('the restart that brings it back', () => words.stream());
  process.stdout.write(JSON.stringify(out));
})();
"""
    hw = {"profile": "lite", "models": "off", "software": {"version": "0.3.0", "commit": "aaaa"},
          "restartable": True, "detected": {}, "quiet": {"on": False}}
    host = {"available": True, "run": "first", "requests": {}, "offered": None}
    proc = subprocess.run([NODE, "-e", driver % {
        "hw": json.dumps(hw), "host": json.dumps(host), "subs": _block("const _sectionSubs = new Map();"),
        "fn": _block("async function renderMachine(root) {",
                     "\n    await Promise.all([readHw(), readSync()]);\n  }\n")}],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    node, sync = ["/api/host", "/api/settings/hardware"], ["/api/settings/sync"]
    assert json.loads(proc.stdout) == [
        ["first", sorted(node + sync), 7, True, True],
        ["a scan ticks", sync, 0, True, True],
        ["a scan ticks again", sync, 0, True, True],
        ["an update ended", node, 1, True, True],
        # the node's state not read: the host's side alone is drawn, the models' row waits for the next word
        ["restarted, its state not read yet", node, 0, False, False],
        ["the node restarted", node, 2, True, True],
        ["nothing moved", node, 0, True, True],
        ["the quiet hours began", node, 1, True, True],
        ["a listener stopped", node, 1, True, True],
        ["the restart that brings it back", node, 1, True, True]]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_sections_subscriptions_end_with_its_body_and_each_drawing_owns_its_own():
    """Review round 1 (M2, L1): a section's subscriptions end when its body
    leaves the page, at the route's signal — not at their next event, so a
    watch of HQPlayer here does not outlive its screen and turn hqpHere's
    next read into a look — and when it is drawn again. A drawing that
    awaited a read while the next one began finds itself ended, and its late
    event ends itself alone, never the drawing after it."""
    driver = r"""
'use strict';
const listeners = new Set();
const window = { addEventListener: (n, fn) => listeners.add(fn), removeEventListener: (n, fn) => listeners.delete(fn) };
const attached = new Set();
const document = { contains: b => attached.has(b) };
%(subs)s
const ended = [];
const sub = name => ({ abort: () => ended.push(name) });
const route = () => [...listeners].forEach(fn => fn());
const out = {};
const a = {}, b = {}, c = {};
attached.add(a);
const first = sectionSubs('support', a);
first.add(sub('a.wake'));
attached.delete(a); attached.add(b);
const second = sectionSubs('support', b);        // drawn again while the first awaited its read
second.add(sub('b.wake'));
out.redrawn = [first.aborted, second.aborted, ended.slice()];
first.live(() => ended.push('a.ran'))();         // the first's late event: ends itself alone
out.late = [second.aborted, ended.slice()];
const other = sectionSubs('machine', c);
attached.add(c);
other.add(sub('c.watch'));
route();                                         // a route within: both bodies still shown
out.stayed = [second.aborted, other.aborted];
attached.delete(b); attached.delete(c);
route();                                         // left: both end at the signal, no event needed
out.left = [second.aborted, other.aborted, ended.slice(), listeners.size];
other.add(sub('c.after'));                       // added after its end: ended at once
out.after = ended.slice(-1);
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run([NODE, "-e", driver % {"subs": _block("const _sectionSubs = new Map();")}],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "redrawn": [True, False, ["a.wake"]],
        "late": [False, ["a.wake"]],
        "stayed": [False, False],
        "left": [True, True, ["a.wake", "b.wake", "c.watch"], 0],
        "after": ["c.after"]}


def test_a_start_asks_the_host_only_once_the_server_listens(monkeypatch):
    """Review round 1 (H1): the agent answers within a second of a request,
    over the Web UI's server; asked while the lifespan still ran, its answer
    was refused and its report lost. The start's three asks wait for the
    moment the server listens; a node with no agent asks nothing."""
    import asyncio
    monkeypatch.chdir(BACKEND)        # main mounts static/ relative to its directory
    import main
    import host_channel
    import serving
    from routers import host as host_router
    asked = []
    monkeypatch.setattr(hardware_profile, "supply_from_kept", lambda: asked.append("kept"))
    monkeypatch.setattr(host_router, "check_if_due", lambda: asked.append("check"))
    monkeypatch.setattr(host_router, "ask_power", lambda: asked.append("power"))
    monkeypatch.setattr(host_router, "leave_request", lambda verb: asked.append(verb))

    async def start(available):
        monkeypatch.setattr(host_channel, "available", lambda: available)
        monkeypatch.setattr(serving, "WEB_LISTENING", asyncio.Event())
        task = asyncio.create_task(main._ask_the_host())
        for _ in range(5):
            await asyncio.sleep(0)
        before = list(asked)
        serving.WEB_LISTENING.set()
        await asyncio.wait_for(task, 5)
        return before, list(asked)

    assert asyncio.run(start(True)) == ([], ["kept", "check", "power", "hqplayer"])
    asked.clear()
    assert asyncio.run(start(False)) == ([], [])          # no agent: no read, kept or new


def test_a_host_task_that_fails_says_so_as_it_ends_and_the_shutdown_passes_it(monkeypatch, caplog):
    """Review round 2 (L-a): a failure of the start's asks was held until the
    shutdown's await, which it then cut short."""
    import asyncio
    import logging
    monkeypatch.chdir(BACKEND)
    import main

    async def broken():
        raise RuntimeError("the database went away")

    async def run():
        task = main._host_task(broken())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return task
    caplog.set_level(logging.ERROR, logger="main")
    task = asyncio.run(run())
    assert task.done() and "broken failed" in caplog.text and "the database went away" in caplog.text


def test_an_offer_is_dated_by_its_first_answer_and_a_daily_check_is_no_news(agent, monkeypatch):
    """The daily check offering the same release again moves the check's row,
    never the offer's onset: its lasting toast is not raised again every day.
    A newer release is a new onset."""
    import asyncio
    import types
    host = pytest.importorskip("routers.host")
    c, _ = agent
    settings_router = pytest.importorskip("routers.settings")
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    req = types.SimpleNamespace(state=types.SimpleNamespace(signer="host-agent"))

    def answer(release):
        asyncio.run(host.answer(host.Answer(verb="check", outcome="offered", release=release), req))
        return host.offered_release()
    first = answer("v0.3.1")
    c.execute("UPDATE host_requests SET answered_at = answered_at + interval '1 day' WHERE verb = 'check'")
    again = answer("v0.3.1")
    assert again == first
    newer = answer("v0.3.2")
    assert newer["release"] == "v0.3.2" and newer["since"] != first["since"]
    # a check that did not run says nothing of the offer: made again, the same onset
    asyncio.run(host.answer(host.Answer(verb="check", outcome="failed", detail="no network"), req))
    assert answer("v0.3.2")["since"] == newer["since"]
    # an offer that stopped and is made again later is a new onset
    asyncio.run(host.answer(host.Answer(verb="check", outcome="current"), req))
    assert host.offered_release() is None
    assert answer("v0.3.2")["since"] != newer["since"]


# -- what stopped listening, said until a restart (B-379, LISTEN-NOTICE-1) ----------------------

def test_the_hardware_answer_says_what_stopped_listening_in_this_process(db, monkeypatch):
    """The page's first load reads the state the stream's word says moved:
    the process's own record (db_pool.listen_stopped), empty while every
    listener runs."""
    settings_router = pytest.importorskip("routers.settings")
    import db_pool
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("off"))
    monkeypatch.setattr(db_pool, "_stopped_hooks", [])
    assert settings_router.get_hardware_profile()["listeners_stopped"] == []
    db_pool.listen_stopped("chat-sse-listener", ["sautium_chat"], RuntimeError("a handler's bug"))
    [said] = settings_router.get_hardware_profile()["listeners_stopped"]
    [stop] = said["stops"]
    assert (said["name"], stop["channels"], stop["error"]) == ("chat-sse-listener", ["sautium_chat"], "RuntimeError")


def _listener_names() -> set:
    """Every name a backend listener goes by: db_pool.Listener's first
    argument, and the names main gives the walk's and the slice cycles'
    loops — each a literal, or the page could not word it — and, on a
    launcher, its own loops' (B-390): every loop of the launcher's process
    told to its backend by a name of the closed set."""
    from desktop import backend_serve
    launcher = (REPO / "desktop" / "p2p" / "p2p_manager.py").read_text(encoding="utf-8")
    told = re.findall(r"on_stopped=partial\(self\._loops_stopped\.stopped, (\w+)\)", launcher)
    assert len(re.findall(r"\bsync_walk\.listen(?:_notifications)?\(", launcher)) == len(told), \
        "a launcher loop told to no backend"
    assert sorted(getattr(backend_serve, name) for name in told) == sorted(backend_serve.LAUNCHER_LOOPS)
    names, calls = set(backend_serve.LAUNCHER_LOOPS), len(backend_serve.LAUNCHER_LOOPS)
    for path in BACKEND.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        calls += len(re.findall(r"\bListener\(", text)) - len(re.findall(r"\bclass Listener\(", text))
        loops = len(re.findall(r"partial\(listen_stopped\b", text))
        assert len(re.findall(r"\blisten_notifications\(", text)) == loops, f"{path}: a loop said nowhere"
        calls += loops
        names |= set(re.findall(r'\bListener\(\s*"([^"]+)"', text))
        names |= set(re.findall(r'partial\(listen_stopped, "([^"]+)"\)', text))
    assert len(names) == calls, "a listener named by anything but a literal, or two by one name"
    return names


def _stopped_js(cases: dict) -> dict:
    fns = "\n".join([_block("const LISTENER_WORDS = {", "\n  };\n"), _block("function copyButtonHtml(attr, label) {"),
                     _block("function machineStoppedRows(hw) {"),
                     _block("function machineSautiumGroup(hw, host) {")])
    driver = r"""
'use strict';
const escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const hwSoftwareRow = () => '<row>Version</row>';
const machineStopParts = () => ({ row: '', button: '' });     // Stop Sautium: test_machine_power_js
const settingsGroup = ({ label, rows = '', buttons = '', cardAttrs = '' }) =>
  `<section${cardAttrs ? ' ' + cardAttrs : ''}>${label}${rows}${buttons}</section>`;
%s
const out = {};
for (const [k, hw] of Object.entries(%s)) out[k] = machineSautiumGroup(hw, {});
out.names = Object.keys(LISTENER_WORDS);
out.empty = Object.entries(LISTENER_WORDS).filter(([, w]) => !w).map(([n]) => n);
process.stdout.write(JSON.stringify(out));
""" % (fns, json.dumps(cases))
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_CHAT = {"name": "chat-sse-listener",
         "stops": [{"channels": ["sautium_chat"], "error": "RuntimeError", "at": "2026-12-11T10:00:00+00:00"}]}
_WALK = {"name": "sync-sse-listener",
         "stops": [{"channels": ["sautium_notices"], "error": "AttributeError", "at": "2026-12-11T10:05:00+00:00"},
                   {"channels": ["sautium_library"], "error": "KeyError", "at": "2026-12-11T10:07:00+00:00"}]}
_SW = {"version": "0.3.8", "commit": "abc1234"}
# The launcher's own loop, as its backend holds the launcher's word (B-390)
_TRIGGERS = {"name": "launcher-sync-listen",
             "stops": [{"channels": ["sautium_quiet"], "error": "KeyError", "at": "2026-12-11T10:03:00+00:00"}]}


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def _stopped_cases() -> dict:
    return _stopped_js({
        "running": {"restartable": True, "software": _SW, "listeners_stopped": []},
        "image": {"restartable": True, "software": _SW, "listeners_stopped": [_CHAT, _WALK]},
        "launcher": {"restartable": False, "software": _SW, "listeners_stopped": [_CHAT]},
        "launcher running": {"restartable": False, "software": _SW, "listeners_stopped": []},
        "launcher loop": {"restartable": False, "software": _SW, "listeners_stopped": [_TRIGGERS]},
        "launcher both": {"restartable": False, "software": _SW, "listeners_stopped": [_CHAT, _TRIGGERS]},
        "launcher loops": {"restartable": False, "software": _SW,
                           "listeners_stopped": [_TRIGGERS, {**_TRIGGERS, "name": "launcher-p2p-listen"}]},
    })


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_this_machine_says_what_stopped_with_the_restart_and_support_beside_it():
    """While anything is stopped, the Sautium group says it in plain words —
    never a channel's id — with its fix beside it: Restart Sautium where the
    node can be restarted from here, the launcher's quit and start where it
    cannot; Support either way, and the details to paste there: every stop
    with its own error and moment. Nothing while every listener runs."""
    out = _stopped_cases()
    assert out["running"] == ('<section>Sautium<row>Version</row><div class="btn-row single"><button class="btn '
                              'btn-secondary" type="button" data-action="restart-node">Restart Sautium</button>'
                              '</div></section>')
    assert out["launcher running"] == "<section>Sautium<row>Version</row></section>"
    image, launcher = out["image"], out["launcher"]
    # Two parts or more are a list under one lead (B-390): chained by "and"
    # nobody could tell where one ended
    assert _text(image) == (
        "Sautium Version Stopped after an error Until a restart These parts of Sautium stopped after an error and "
        "stay stopped until Sautium starts again: New chat messages on open pages Live updates on open pages "
        "Restart Sautium to bring them back, and tell Support so the error gets fixed: the details say "
        "what stopped. Copy the details Restart Sautium Support")
    assert ('again:<ul class="stopped-parts"><li>New chat messages on open pages</li><li>Live updates on open '
            'pages</li></ul> Restart Sautium') in image
    assert re.search(r'<div class="btn-row"><button class="btn btn-primary" type="button" data-action="restart-node"'
                     r'[^>]*>Restart Sautium</button><button class="btn btn-secondary" type="button" '
                     r'data-action="machine-support">Support</button></div>', image)
    assert "sautium_chat" not in _text(image)
    details = re.search(r'data-copy-text="([^"]*)"', image).group(1)
    assert details == ("Sautium 0.3.8 abc1234\n"
                       "chat-sse-listener: sautium_chat stopped (RuntimeError) at 2026-12-11T10:00:00+00:00\n"
                       "sync-sse-listener: sautium_notices stopped (AttributeError) at 2026-12-11T10:05:00+00:00\n"
                       "sync-sse-listener: sautium_library stopped (KeyError) at 2026-12-11T10:07:00+00:00")
    assert _text(launcher) == (
        "Sautium Version Stopped after an error Until a restart New chat messages on open pages: this part of "
        "Sautium stopped after an error and stays stopped until Sautium starts again. Quit Sautium from its "
        "launcher and start it again to bring it back, and tell Support so the error gets fixed: the details "
        "say what stopped. Copy the details Support")
    assert "restart-node" not in launcher and re.search(
        r'<div class="btn-row single"><button class="btn btn-secondary" type="button" data-action="machine-support"'
        r'>Support</button></div>', launcher)
    # A launcher's own loop (B-390), alone and beside the backend's: its
    # words, its fix the launcher's quit and start, its stop in the details
    assert _text(out["launcher loop"]) == (
        "Sautium Version Stopped after an error Until a restart Syncing when asked and pausing background work "
        "while you listen: this part of Sautium stopped after an error and stays stopped until "
        "Sautium starts again. Quit Sautium from its launcher and start it again to bring it back, and tell "
        "Support so the error gets fixed: the details say what stopped. Copy the details Support")
    assert _text(out["launcher both"]).startswith(
        "Sautium Version Stopped after an error Until a restart These parts of Sautium stopped after an error and "
        "stay stopped until Sautium starts again: New chat messages on open pages Syncing when asked and pausing "
        "background work while you listen Quit Sautium from its launcher and start it again to bring them back")
    assert ('<ul class="stopped-parts"><li>Syncing when asked and pausing background work while you listen</li>'
            '<li>Sending chat messages and Support reports at once</li></ul> Quit Sautium') in out["launcher loops"]
    assert re.search(r'data-copy-text="([^"]*)"', out["launcher both"]).group(1) == (
        "Sautium 0.3.8 abc1234\n"
        "chat-sse-listener: sautium_chat stopped (RuntimeError) at 2026-12-11T10:00:00+00:00\n"
        "launcher-sync-listen: sautium_quiet stopped (KeyError) at 2026-12-11T10:03:00+00:00")
    assert "restart-node" not in out["launcher loop"] + out["launcher both"] + out["launcher loops"]
    # One part stays a sentence
    assert "<ul" not in out["launcher"] + out["launcher loop"]
    # Every listener the backend runs has its words, and no word stands for a listener gone
    assert set(out["names"]) == _listener_names() and out["empty"] == []
    # Support is the Support screen's own: writing to it, the diagnostics switch
    assert "'machine-support': () => navigate('more/support')" in SOURCE


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_trail_ends_on_the_fix_of_what_stopped():
    """listen_stopped's trail ends on Restart Sautium; where the launcher
    restarts the node, on the tile (the drawer's mark): no control on the
    page ends it, and the line says how. Nothing is marked while every
    listener runs."""
    out = _stopped_cases()
    assert ('data-action="restart-node" data-guide="listen_stopped">Restart Sautium</button>') in out["image"]
    assert "data-guide" not in (out["running"] + out["launcher running"] + out["launcher"]
                                + out["launcher loop"] + out["launcher both"] + out["launcher loops"])
