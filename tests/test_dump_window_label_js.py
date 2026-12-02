"""backend/static/app-shell.js's "Opens at" label of the dumps' night window
under Node, with the browser's zone set by TZ: bare where the browser's clock
reads the same as the window's zone at its next opening, else the hour with
that zone's offset from UTC — never a zone's name (B-252: a Ukrainian Windows
worded its zone "Фінляндія (зима)" on an English screen). The payload is
dump_job.Window's own; app-shell.js's function runs as written; skipped where
Node is not."""

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import dump_job  # noqa: E402

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _function(head: str) -> str:
    start = SOURCE.index(f"\n  function {head} {{\n") + 1
    return SOURCE[start:SOURCE.index("\n  }\n", start) + len("\n  }")]


def _const(name: str) -> str:
    start = SOURCE.index(f"\n  const {name} = ") + 1
    return SOURCE[start:SOURCE.index("\n", start)]


DRIVER = r"""
'use strict';
%(hh)s
%(label)s
process.stdout.write(JSON.stringify(_dumpWindowStartLabel(%(w)s)));
"""


def _label(zone, now, browser_zone, start=3):
    w = dump_job.Window(start, 4, zone)
    opens = w.next_start(now)
    payload = {"start": start, "hours": 4, "zone": zone,
               "opens_at": datetime.fromtimestamp(opens, timezone.utc).isoformat(),
               "opens_utc_offset_min": w.utc_offset_min(opens)}
    driver = DRIVER % {"hh": _const("_hh"), "label": _function("_dumpWindowStartLabel(w)"),
                       "w": json.dumps(payload)}
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30,
                          env={**os.environ, "TZ": browser_zone})
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _utc(*a) -> float:
    return datetime(*a, tzinfo=timezone.utc).timestamp()


DECEMBER = _utc(2026, 12, 1, 12)


def test_the_same_offset_is_no_label():
    assert _label("Europe/Kyiv", DECEMBER, "Europe/Kyiv") == "03:00"
    # A browser whose engine names the zone otherwise ("Europe/Kiev") is the same clock
    assert _label("Europe/Kyiv", DECEMBER, "Europe/Kiev") == "03:00"
    # Another zone at the same offset then: Helsinki, the zone Windows calls "FLE"
    assert _label("Europe/Kyiv", DECEMBER, "Europe/Helsinki") == "03:00"


def test_another_offset_is_the_hour_with_the_windows_offset():
    assert _label("Europe/Kyiv", DECEMBER, "America/New_York") == "03:00 · UTC+02:00"
    assert _label("America/New_York", DECEMBER, "Europe/Kyiv", start=1) == "01:00 · UTC-05:00"
    assert _label("Asia/Kolkata", DECEMBER, "UTC") == "03:00 · UTC+05:30"
    assert _label("America/St_Johns", DECEMBER, "UTC") == "03:00 · UTC-03:30"
    assert _label("UTC", DECEMBER, "Asia/Tokyo") == "03:00 · UTC+00:00"


def test_the_offsets_are_compared_at_the_next_opening_across_a_clocks_change():
    """The day before Kyiv springs forward (2027-03-28) Kyiv is +02:00 and
    Istanbul +03:00; at the window's next opening both are +03:00."""
    before = _utc(2027, 3, 27, 12)
    assert _label("Europe/Kyiv", before, "Europe/Istanbul") == "03:00"
    # A week earlier the opening is before the change: the offsets differ then
    assert _label("Europe/Kyiv", _utc(2027, 3, 20, 12), "Europe/Istanbul") == "03:00 · UTC+02:00"


def test_the_night_the_clocks_skip_the_start_the_label_names_the_moment_it_opens():
    """Kyiv's 03:00 does not exist on 2027-03-28: the window opens at the
    change, 04:00 at +03:00 (01:00 UTC) — the hour said with the offset is
    that one, never 03:00 beside +03:00, an hour before it opens."""
    assert _label("Europe/Kyiv", _utc(2027, 3, 27, 12), "UTC") == "04:00 · UTC+03:00"
    assert _label("Europe/Kyiv", _utc(2027, 3, 28, 12), "UTC") == "03:00 · UTC+03:00"


@pytest.mark.skipif(not hasattr(__import__("time"), "tzset"), reason="the machine's zone is set by TZ on Unix")
def test_a_machine_zone_is_its_offset_whatever_the_machine_calls_it(monkeypatch):
    """No zone set: the machine's own clock, said by its offset — the name
    the machine gives its zone (here "FLE", Windows' word) never shows."""
    import time
    monkeypatch.setenv("TZ", "FLE-2")
    time.tzset()
    try:
        assert time.strftime("%Z") == "FLE"
        assert _label(None, DECEMBER, "Europe/Kyiv") == "03:00"
        label = _label(None, DECEMBER, "Europe/London")
        assert label == "03:00 · UTC+02:00" and "FLE" not in label
    finally:
        monkeypatch.undo()
        time.tzset()
