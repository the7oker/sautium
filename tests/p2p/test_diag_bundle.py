"""Support diagnostics — the collector's pure parts (desktop/diag_bundle.py)
and the node-local spool / session marker (desktop/p2p/diag_events.py).
The SQL paths run in `python -m desktop.p2p.diag_events --selftest`."""

import json
from pathlib import Path

from desktop import diag_bundle
from desktop.p2p import diag_events


def test_config_allowlist_drops_every_credential():
    config = {
        "version": 3, "music_path": "E:/Music", "provider": "claude_code",
        "api_keys": {"anthropic": "sk-ant-secret", "openai": "sk-openai-secret"},
        "openai_compat": {"base_url": "http://x", "api_key": "compat-secret", "model": "m", "name": "n"},
        "hqplayer": {"enabled": True, "host": "h", "port": 4321},
        "ports": {"postgres": 15432, "web": 18000},
        "postgres_password": "pg-secret",
        "lastfm": {"username": "vale", "session_key": "lastfm-secret", "pending_auth": False},
        "p2p": {"node_name": "n", "listen_port": 20123, "docker_ports": [8801],
                "manual_peers": ["1.2.3.4:5"], "chat_enabled": True},
        "sync": {}, "mb_slice": {"serve": True},
        "claude_code_available": True, "first_run_complete": True,
    }
    out = diag_bundle.config_allowlisted(config)
    flat = json.dumps(out)
    for secret in ("sk-ant-secret", "sk-openai-secret", "compat-secret", "pg-secret",
                   "lastfm-secret", "lastfm", "api_keys", "postgres_password", "session_key",
                   "manual_peers", "vale", "node_name"):
        assert secret not in flat
    assert out["p2p"] == {"listen_port": 20123, "docker_ports": [8801], "chat_enabled": True}
    assert out["openai_compat"] == {"base_url": "http://x", "model": "m", "name": "n"}
    assert out["ports"]["web"] == 18000 and out["hqplayer"] == {
        "enabled": True, "host": "another machine", "port": 4321}


def test_settings_allowlist_never_names_a_credential_key():
    for key in ("ai.api_key", "lastfm.session_key", "lastfm.ticket", "auth.token_epoch"):
        assert key not in diag_bundle.SETTINGS_KEYS
        assert not key.startswith(diag_bundle.SETTINGS_KEY_PREFIXES)
    assert "ai.provider" in diag_bundle.SETTINGS_KEYS
    assert "sync.last_at".startswith(diag_bundle.SETTINGS_KEY_PREFIXES)


def test_the_hardware_block_goes_by_named_fields():
    """The report of every start took the screen's answer whole: a field the
    screen gained went to the master unseen, as the quiet hours with the
    owner's time zone did (B-607 c)."""
    class Backend:
        def get(self, path, timeout=5):
            return {"/api/settings/hardware": {
                "profile": "lite", "models_stage": None,
                "detected": {"device": "cpu", "ram_gb": 16.0, "serial": "new"},
                "quiet": {"on": True, "zone": "Europe/Kyiv"}, "dumps_window": {"zone": "Europe/Kyiv"},
                "of_a_later_release": "new"}}.get(path)

    sources = diag_bundle.launcher_sources({}, Path("/nonexistent"))
    sources.backend = Backend()
    assert diag_bundle.system_facts(sources)["hardware"] == {
        "profile": "lite", "models_stage": None, "detected": {"device": "cpu", "ram_gb": 16.0}}


def test_tail_cuts_at_a_line_boundary(tmp_path):
    path = tmp_path / "backend.log"
    lines = [f"line {i:04d} " + "x" * 40 for i in range(200)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    whole, truncated = diag_bundle.tail(path, limit=10 ** 6)
    assert not truncated and whole.startswith("line 0000")
    part, truncated = diag_bundle.tail(path, limit=1000)
    assert truncated
    assert part.startswith("line ")                 # never a half line
    assert part.endswith(lines[-1] + "\n") and len(part.encode()) <= 1000


def test_report_carries_scrubbed_log_tails_and_the_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(diag_bundle, "system_facts", lambda sources, conn=None: {
        "commit": "abc1234", "asks_the_backend": sources.backend is not None})
    (tmp_path / "launcher.log").write_text(
        "INFO: Backend started\n"
        "ERROR: connect postgresql://sautium:hunter2@127.0.0.1:15432/sautium refused\n"
        "WARNING: retry with password=hunter2\n", encoding="utf-8")
    lines = [f"line {i:05d} " + "x" * 60 for i in range(6000)]
    (tmp_path / "backend.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    path = diag_bundle.save_report(data_dir=tmp_path, config={}, state="Failed to start services",
                                   detail="Waiting for backend to be ready...")
    assert path.parent == tmp_path / "reports" and path.suffix == ".txt"
    text = path.read_text(encoding="utf-8")
    assert "hunter2" not in text
    assert "State: Failed to start services" in text
    assert "Detail: Waiting for backend to be ready..." in text
    assert '"commit": "abc1234"' in text
    assert '"asks_the_backend": false' in text           # the report never asks a dead port
    assert "== launcher.log ==" in text
    assert f"== backend.log (last {diag_bundle.REPORT_LOG_TAIL_BYTES // 1024} KB) ==" in text
    assert text.endswith(lines[-1] + "\n") and "line 00000 " not in text
    assert "server.log" not in text                      # absent logs are skipped


def test_report_survives_a_broken_fact_collector(tmp_path, monkeypatch):
    def broken(config, **kw):
        raise RuntimeError("nvidia-smi hung")
    monkeypatch.setattr(diag_bundle, "system_facts", broken)
    (tmp_path / "bootstrap.log").write_text("pip install failed\n", encoding="utf-8")
    text = diag_bundle.save_report(data_dir=tmp_path, config={}, state="Setup failed",
                                   detail="").read_text(encoding="utf-8")
    assert "(not collected: nvidia-smi hung)" in text
    assert "Detail: -" in text
    assert "== bootstrap.log ==\npip install failed" in text


def test_report_keeps_the_logs_it_can_read(tmp_path, monkeypatch):
    monkeypatch.setattr(diag_bundle, "system_facts", lambda config, **kw: {})
    (tmp_path / "pgdata").mkdir()
    (tmp_path / "pgdata" / "server.log").write_text("FATAL: lock file\n", encoding="utf-8")
    (tmp_path / "launcher.log").write_text("Startup failed\n", encoding="utf-8")
    real_tail = diag_bundle.tail

    def tail(path, limit):
        if path.name == "server.log":
            raise PermissionError(13, "Permission denied", str(path))
        return real_tail(path, limit)
    monkeypatch.setattr(diag_bundle, "tail", tail)
    text = diag_bundle.save_report(data_dir=tmp_path, config={}, state="s",
                                   detail="d").read_text(encoding="utf-8")
    assert "== pgdata/server.log ==\n(not read: [Errno 13] Permission denied" in text
    assert "== launcher.log ==\nStartup failed" in text


def test_a_report_that_was_written_is_never_reported_lost(tmp_path, monkeypatch):
    from desktop import utils
    monkeypatch.setattr(diag_bundle, "system_facts", lambda config, **kw: {})

    def no_file_manager(path):
        raise FileNotFoundError(2, "No such file or directory", "xdg-open")
    monkeypatch.setattr(utils, "show_in_file_manager", no_file_manager)
    line = diag_bundle.save_and_show(data_dir=tmp_path, config={}, state="s", detail="d")
    saved = next((tmp_path / "reports").iterdir())
    assert line == f"Report saved: {saved}"

    shown = []
    monkeypatch.setattr(utils, "show_in_file_manager", shown.append)
    line = diag_bundle.save_and_show(data_dir=tmp_path, config={}, state="s", detail="d")
    assert line.startswith("Saved and selected in the file manager")
    assert shown and shown[0].parent == tmp_path / "reports"


def test_spool_and_session_marker(tmp_path):
    assert diag_events.write_session_marker(tmp_path, build="abc") is None
    marker = json.loads((tmp_path / "diag" / "session.json").read_text())
    assert marker["build"] == "abc" and marker["started_at"]
    previous = diag_events.write_session_marker(tmp_path)     # unclean: still there
    assert previous["build"] == "abc"
    diag_events.clear_session_marker(tmp_path)
    assert diag_events.write_session_marker(tmp_path) is None
    diag_events.clear_session_marker(tmp_path)
    diag_events.clear_session_marker(tmp_path)                 # idempotent

    diag_events.spool(tmp_path, "agent.signin_timeout", {"agent": "claude", "source": "wizard"})
    diag_events.spool(tmp_path, "service.start_failed", {"step": "postgres"})
    rows = [json.loads(l) for l in (tmp_path / "diag" / "spool.jsonl").read_text().splitlines()]
    assert [r["kind"] for r in rows] == ["agent.signin_timeout", "service.start_failed"]
    assert rows[0]["detail"]["agent"] == "claude" and rows[0]["ts"]


def test_an_event_neither_the_database_nor_the_disk_takes_costs_only_itself(tmp_path, caplog):
    # The watchdog records a crash before it restarts the backend or shows the
    # node down: a full disk under a dead PostgreSQL must not end it there
    not_a_dir = tmp_path / "data"
    not_a_dir.write_text("")                     # diag/ cannot be made under a file
    assert diag_events.record_or_spool("postgresql://x:y@127.0.0.1:1/z", not_a_dir,
                                       "backend.crashed", {"rc": 1}) is False
    assert "backend.crashed lost — neither the database nor the spool took it" in caplog.text


def test_the_library_in_a_silent_bundle_carries_no_folder_name_or_label():
    """LIBRARY-FOLDERS-1, review round 1 (M3): the jobs scope leaves without
    the person's tick, so the Library's folders go as states and counts —
    a disk's label and a folder's name are the person's own words."""
    library = {"total_tracks": 3,
               "folders": [{"id": 1, "path": "/media/sautium/4A21/Music", "name": "Grandma's stick · Music",
                            "label": "Grandma's stick", "connected": False, "disk": True, "albums": 2,
                            "tracks": 9, "away_copies": 0, "forgettable": True, "pullable": False}],
               "new_disks": [{"path": "/media/sautium/77AA", "uuid": "77AA", "label": "Bob's party mix",
                              "audio_files": 40, "capped": False}],
               "scan": {"progress": "Scan complete — Grandma's stick · Music was not scanned: it is not connected",
                        "prune_plan": {"id": "p", "kind": "folder", "name": "Grandma's stick · Music"}}}
    scan = {"progress": "Forget Bob's party mix waits for your answer",
            "prune_plan": {"id": "p", "kind": "folder", "name": "Grandma's stick · Music"}}
    lib, sc = diag_bundle._without_folder_names(library, scan)
    text = repr((lib, sc))
    for word in ("Grandma", "Bob", "4A21", "77AA"):
        assert word not in text, word
    assert lib["folders"] == [{"connected": False, "disk": True, "albums": 2, "tracks": 9, "away_copies": 0}]
    assert lib["new_disks"] == 1 and lib["total_tracks"] == 3
    assert lib["scan"]["progress"] == "Scan complete — <folder> was not scanned: it is not connected"
    assert sc["progress"] == "Forget <folder> waits for your answer"
    assert diag_bundle._without_folder_names(None, None) == (None, None)
