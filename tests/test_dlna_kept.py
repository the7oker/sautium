"""The renderers a node keeps (B-369, DLNA-REMEMBER-1): every renderer chosen
as the output stays in the Output picker's list across restarts, by its UDN
with the addresses it was reached at — one list, `output.dlna_pinned`, beside
the renderers added by address. Only the owner's Forget takes one out, and
its Undo puts it back as it was.

On the module's scratch database: the settings are the node's own rows."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("async_upnp_client")

import db_migrate  # noqa: E402
from routers import player  # noqa: E402
from routers.settings import _read, _write  # noqa: E402

SPEAKER = {"udn": "uuid:speaker-1", "name": "Speaker", "model": "T1",
           "location": "http://192.0.2.40:49152/d.xml",
           "locations": ["http://192.0.2.40:49152/d.xml", "http://100.64.0.9:49152/d.xml"]}


def _restart(monkeypatch) -> None:
    """What a new process holds of the renderers: nothing but the settings."""
    for name, value in (("_dlna_discovered", {}), ("_dlna_reached", None), ("_dlna_added", {}),
                        ("_dlna_looked", {})):
        monkeypatch.setattr(player, name, value, raising=False)


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    import db_pool
    import psycopg2.pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings")
    _restart(monkeypatch)
    yield conn
    conn.close()
    pool.closeall()


def _rows() -> list:
    return [(r["udn"], r["name"], r.get("pinned", False)) for r in player._dlna_rows()]


def _forget(udn: str) -> dict:
    return asyncio.run(player.dlna_remove(player.DlnaRemoveRequest(udn=udn)))


def _undo(answer: dict) -> dict:
    return asyncio.run(player.dlna_restore(player.DlnaRestoreRequest(
        renderer=answer["renderer"], pinned=answer["pinned"], chosen=answer["chosen"])))


def test_forget_takes_a_kept_renderer_out_for_good_and_undo_puts_it_back(node, monkeypatch):
    """Forgotten, the speaker — kept and the output chosen — is no row, after
    a restart too; its Undo puts back its pin and the selection, addresses
    and all, and it is a row again after the next restart."""
    _write("output.dlna_pinned", [SPEAKER])
    _write("output.type", "dlna")
    _write("output.dlna_renderer", {**SPEAKER, "answering": True})
    answer = _forget("UUID:SPEAKER-1")
    assert (answer["removed"], answer["pinned"], answer["chosen"], answer["output"]) == (True, True, True, True)
    assert answer["renderer"] == SPEAKER
    assert (_read("output.dlna_pinned"), _read("output.dlna_renderer")) == ([], None)
    _restart(monkeypatch)
    assert _rows() == []
    _undo(answer)
    _restart(monkeypatch)
    assert _rows() == [("uuid:speaker-1", "Speaker", True)]
    assert _read("output.dlna_pinned") == [SPEAKER]
    assert _read("output.dlna_renderer") == SPEAKER


def test_undo_takes_back_no_choice_made_since(node, monkeypatch):
    """Another renderer chosen between the Forget and its Undo stays the
    output; the speaker is kept again."""
    other = {**SPEAKER, "udn": "uuid:kitchen-1", "name": "Kitchen"}
    _write("output.dlna_pinned", [SPEAKER])
    _write("output.dlna_renderer", SPEAKER)
    _write("output.type", "hqplayer")
    answer = _forget(SPEAKER["udn"])
    # the selection it held is given back, but the output was HQPlayer: the
    # toast says nothing of an output to choose
    assert (answer["chosen"], answer["output"]) == (True, False)
    _write("output.dlna_renderer", other)
    _undo(answer)
    assert _read("output.dlna_renderer") == other
    assert [p["udn"] for p in _read("output.dlna_pinned")] == ["uuid:speaker-1"]


def test_a_renderer_only_a_scan_found_comes_back_as_found_not_kept(node, monkeypatch):
    monkeypatch.setattr(player, "_dlna_discovered", {"uuid:speaker-1": SPEAKER})
    answer = _forget(SPEAKER["udn"])
    assert (answer["removed"], answer["pinned"], answer["chosen"]) == (True, False, False)
    assert _rows() == []
    _undo(answer)
    assert _rows() == [("uuid:speaker-1", "Speaker", False)]
    assert _read("output.dlna_pinned") is None


def test_the_output_forgotten_with_no_pin_comes_back_kept(node, monkeypatch):
    """The selection is always among the renderers kept: a renderer chosen on
    a node whose pick was never kept (an older node's), forgotten and put
    back, is kept as well as chosen."""
    _write("output.dlna_renderer", SPEAKER)
    answer = _forget(SPEAKER["udn"])
    assert (answer["removed"], answer["pinned"], answer["chosen"]) == (True, False, True)
    _undo(answer)
    _restart(monkeypatch)
    assert _rows() == [("uuid:speaker-1", "Speaker", True)]
    assert _read("output.dlna_renderer") == SPEAKER


def test_undo_after_a_pick_keeps_what_the_pick_wrote(node):
    """Forgotten, chosen again at a new address, then the Undo: the pick's
    record stands, the address the Undo knew joins behind it."""
    _write("output.dlna_pinned", [SPEAKER])
    answer = _forget(SPEAKER["udn"])
    moved = {"udn": SPEAKER["udn"], "name": "Speaker", "location": "http://192.0.2.41:49152/d.xml"}
    player.choose_renderer(moved)
    _undo(answer)
    (pin,) = _read("output.dlna_pinned")
    assert pin["location"] == moved["location"]
    assert pin["locations"] == [moved["location"], *SPEAKER["locations"]]


@pytest.mark.parametrize("renderer", [
    {**SPEAKER, "udn": ""}, {**SPEAKER, "udn": "   "}, {**SPEAKER, "location": "https://192.0.2.40/d.xml"},
    {**SPEAKER, "locations": ["file:///etc/passwd"]}])
def test_undo_refuses_a_record_a_scan_would_not_have_taken(node, renderer):
    """Refused at the route's door (a 422), before anything is written."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(player.router)
    r = TestClient(app).post("/api/player/outputs/dlna/restore",
                             json={"renderer": renderer, "pinned": True, "chosen": True})
    assert r.status_code == 422
    assert _read("output.dlna_pinned") is None and _read("output.dlna_renderer") is None


# -- dlna_kept_v1: the renderer last chosen, kept once at the start ----------------------------

def _keep_last(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    try:
        return db_migrate._keep_last_renderer(conn)
    finally:
        conn.close()


def _set(cur, **rows) -> None:
    for key, value in rows.items():
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)",
                    (key, json.dumps(value)))


def test_the_renderer_last_chosen_is_kept_by_the_start_step_once(node, scratch_dsn):
    """A node from before: the speaker it last played to, chosen and since
    left for HQPlayer, joins the renderers it keeps — under its UDN's one
    form, what its row said then dropped — beside the one added by address;
    a second run changes nothing."""
    added = {"udn": "uuid:shelf-1", "name": "Shelf", "location": "http://192.0.2.50:80/d.xml"}
    with node.cursor() as cur:
        _set(cur, **{"output.type": "hqplayer", "output.dlna_pinned": [added],
                     "output.dlna_renderer": {**SPEAKER, "udn": "UUID:SPEAKER-1", "answering": True,
                                              "pinned": False, "kind": "dlna"}})
    assert _keep_last(scratch_dsn) is True
    assert _read("output.dlna_pinned") == [added, SPEAKER]
    assert _keep_last(scratch_dsn) is False
    assert _read("output.dlna_pinned") == [added, SPEAKER]


def test_the_start_step_writes_nothing_on_a_node_that_never_chose_a_renderer(node, scratch_dsn):
    assert _keep_last(scratch_dsn) is False
    assert _read("output.dlna_pinned") is None


def test_the_start_step_keeps_what_the_picker_keeps_of_a_renderer():
    """db_migrate runs before anything serves and imports no router: its
    copy of the record's fields is the router's."""
    assert db_migrate._RENDERER_FIELDS == player._RECORD_FIELDS


def test_a_pick_keeps_the_renderer_under_its_udns_one_form(node, monkeypatch):
    player.choose_renderer({**SPEAKER, "udn": "UUID:SPEAKER-1", "answering": False, "pinned": True})
    assert _read("output.dlna_renderer") == SPEAKER
    assert _read("output.dlna_pinned") == [SPEAKER]
    _restart(monkeypatch)
    assert _rows() == [("uuid:speaker-1", "Speaker", True)]


def test_the_start_step_is_wired_into_the_start():
    import inspect
    pending = inspect.getsource(db_migrate.apply_pending)
    assert 'if not _marked(conn, "dlna_kept_v1"):' in pending
    assert "_keep_last_renderer(conn)" in pending
