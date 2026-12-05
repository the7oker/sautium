"""The admission gate at the backend's start (backend/main.py, _gate_at_start;
B-268 (d)): the price unit is measured on every node, and the gate is built
eagerly where the node has a key. A node with none — every console-made node
before its account — builds none and says so at debug: the eager build read
`None["public_key_hex"]` and the start said "gate price calibration skipped"
of a calibration that had run. The key's arrival builds it where this process
serves the peer surface (_gate_follows_identity); a launcher-mode backend's
gate is built as before, at a start with a key."""

import asyncio
import logging
import sys
from types import SimpleNamespace

import pytest

from tests.conftest import REPO_ROOT

BACKEND = REPO_ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


@pytest.fixture
def start(monkeypatch, tmp_path):
    """main with a measured price and no gate yet, over an empty identity
    folder: the node has no key."""
    monkeypatch.chdir(BACKEND)        # main mounts static/ relative to its directory
    import main
    import p2p_app
    import p2p_identity
    from config import settings
    measured = []
    monkeypatch.setattr(p2p_app, "_price", lambda: SimpleNamespace(
        calibrate_w=lambda: measured.append("w"), w_ms=1.0))
    monkeypatch.setattr(p2p_app, "_gate_svc", None)
    monkeypatch.setattr(settings, "p2p_identity_dir", str(tmp_path))
    monkeypatch.setattr(p2p_identity, "_identity_cache", None)
    return SimpleNamespace(main=main, p2p_app=p2p_app, p2p_identity=p2p_identity,
                           settings=settings, measured=measured)


def test_a_node_with_no_key_measures_the_price_and_builds_no_gate(start, caplog):
    caplog.set_level(logging.DEBUG, logger="main")
    asyncio.run(start.main._gate_at_start())       # the gate's own build: it would raise here
    assert start.measured == ["w"]
    assert start.p2p_app._gate_svc is None
    said = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "main"]
    assert said == [(logging.INFO, "gate price unit w = 1.0 ms"),
                    (logging.DEBUG, "admission gate: not built at start — the node has no key yet")]


def test_the_key_builds_it_at_its_arrival_or_at_a_start_launcher_mode_as_before(start, monkeypatch):
    built = []
    monkeypatch.setattr(start.p2p_app, "_gate", lambda: built.append("gate"))
    monkeypatch.setattr(start.p2p_identity, "resolve_identity",
                        lambda _settings: {"public_key_hex": "ab" * 32})
    monkeypatch.setattr(start.settings, "p2p_enabled", True)
    monkeypatch.setattr(start.settings, "p2p_sync_port", 8801)
    asyncio.run(start.main._gate_follows_identity())     # the key arrived: p2p_identity.changed
    asyncio.run(start.main._gate_at_start())             # a start with a key
    assert built == ["gate", "gate"]
    monkeypatch.setattr(start.settings, "p2p_sync_port", 0)    # launcher mode
    asyncio.run(start.main._gate_follows_identity())
    assert built == ["gate", "gate"]                     # its key's arrival builds none, as before
    asyncio.run(start.main._gate_at_start())
    assert built == ["gate", "gate", "gate"]             # its start with a key does, as before
