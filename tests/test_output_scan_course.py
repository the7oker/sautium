"""The Output scan as the node says it (routers/player.py scan_said and
_ScanCourse; OUTPUT-SCAN-1, B-222): opening the picker started a scan that
said nothing, an empty list read the same before, during and after it, and a
renderer an earlier scan found left the list with no word when this one did
not reach it.

The scan's course — its start, its phases, the addresses asked of the total
(coalesced by count), its end — is the whole state each time, told on the
Library stream by name (`outputs`) and carried by GET /outputs. A renderer the
node knows that the last scan did not reach stays listed as not answering now,
and the scan asks every address it remembers a renderer at directly. The
sweep and the devices are faked: no datagram leaves the test, and the only
renderers are HTTP servers on loopback.
"""

import asyncio
import contextlib
import ipaddress
import sys
import threading
from pathlib import Path

import pytest
from aiohttp import web

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("async_upnp_client")

import hqp_library  # noqa: E402
from playback.local import devices  # noqa: E402
from routers import player  # noqa: E402
from routers import settings as settings_router  # noqa: E402


class Renderer:
    """A renderer's description served on loopback, for as long as it answers."""

    def __init__(self, udn: str, name: str, slow: float = 0.0) -> None:
        self.udn, self.name, self.slow = udn, name, slow
        self.asked = threading.Event()              # its description was asked for
        self.asks = 0                               # how many times
        self.told = threading.Condition()
        self.gate: threading.Event | None = None    # set: it answers only once this is
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.runner = None
        self.port = self._run(self._listen(0))

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    async def _listen(self, port: int) -> int:
        async def described(_request):
            with self.told:
                self.asks += 1
                self.told.notify_all()
            self.asked.set()
            if self.gate is not None:
                await asyncio.get_running_loop().run_in_executor(None, self.gate.wait, 15)
            await asyncio.sleep(self.slow)          # a radio waking from power-save
            return web.Response(content_type="text/xml", text=(
                '<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0"><device>'
                '<deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>'
                f'<friendlyName>{self.name}</friendlyName><manufacturer>Test</manufacturer>'
                f'<modelName>T1</modelName><UDN>{self.udn}</UDN></device></root>'))
        app = web.Application()
        app.router.add_get("/d.xml", described)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        return site._server.sockets[0].getsockname()[1]

    @property
    def location(self) -> str:
        return f"http://127.0.0.1:{self.port}/d.xml"

    def sleep(self) -> None:
        """Its app closed: every request to it is refused."""
        self._run(self.runner.cleanup())

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.sleep()
        self.loop.call_soon_threadsafe(self.loop.stop)


@pytest.fixture
def renderers():
    made = []

    def make(udn: str = "uuid:shelf-1", name: str = "Shelf", slow: float = 0.0) -> Renderer:
        made.append(Renderer(udn, name, slow))
        return made[-1]
    yield make
    for r in made:
        r.close()


class Lan:
    """The network a scan meets: one /24 and a tailnet peer, every address
    asked through a fake probe — silent unless `answers` names it, and held
    until `released` where `held` names it."""

    def __init__(self) -> None:
        self.answers: dict = {}
        self.held: dict = {}
        self.asked: list = []
        self.store: dict = {}
        self.told: list = []
        self.cond = threading.Condition()

    def probe(self, ip: str):
        with self.cond:
            self.asked.append(ip)
        if ip in self.held:
            assert self.held[ip].wait(15), f"{ip} was never released"
        return self.answers.get(ip, ([], None))

    def tell(self, kind: str) -> None:
        if kind == "outputs":
            with self.cond:
                self.told.append(player.scan_said())
                self.cond.notify_all()

    def wait_for(self, check, what: str) -> dict:
        with self.cond:
            assert self.cond.wait_for(lambda: self.told and check(self.told[-1]), 15), what
            return self.told[-1]


@pytest.fixture
def lan(monkeypatch):
    import async_upnp_client.search as search
    import tls_gen
    net = Lan()

    async def no_multicast(*_a, **_k):
        return None
    monkeypatch.setattr(search, "async_search", no_multicast)
    monkeypatch.setattr(tls_gen, "detect_private_host_ips", lambda: [])
    monkeypatch.setattr(player, "_lan_subnets", lambda: [ipaddress.ip_network("192.0.2.0/24")])
    monkeypatch.setattr(player, "_tailnet_peers", lambda: ["100.64.0.9"])
    monkeypatch.setattr(player, "_sweep_probe", net.probe)
    monkeypatch.setattr(settings_router, "_read", lambda key, *a, **k: net.store.get(key))
    monkeypatch.setattr(settings_router, "_write", lambda key, value: net.store.__setitem__(key, value))
    monkeypatch.setattr(settings_router, "_tell_library_streams", net.tell)
    monkeypatch.setattr(player, "_db_query", lambda *a, **k: [])
    monkeypatch.setattr(hqp_library, "driven", lambda: None)
    monkeypatch.setattr(devices, "list_devices", lambda: [])
    monkeypatch.setattr(player, "_scan_said", {"boot": "test", "seq": 0, "running": None, "last": None})
    monkeypatch.setattr(player, "_scan_running", None)
    monkeypatch.setattr(player, "_hqp_discovered", {})
    monkeypatch.setattr(player, "_hqp_scanned", False)
    monkeypatch.setattr(player, "_dlna_discovered", {})
    monkeypatch.setattr(player, "_dlna_reached", None)
    monkeypatch.setattr(player, "_dlna_added", {})
    monkeypatch.setattr(player, "_dlna_forgotten", {})
    return net


def _rows() -> list:
    return next(o for o in player.get_outputs()["outputs"] if o["type"] == "dlna")["renderers"]


def test_a_scan_that_finds_nothing_says_its_course_and_what_it_looked_through(lan):
    """Its start, the sweep's total and what it covers, the count rising to
    the total, the reading, the end: what it looked through, that nothing
    answered — each state whole, each newer than the one before, and the
    count told at most _SCAN_STEPS times a sweep."""
    result = asyncio.run(player._scan_run())
    assert result["renderers"] == []
    told = lan.told
    assert [s["seq"] for s in told] == sorted({s["seq"] for s in told})
    start, asking = told[0]["running"], told[1]["running"]
    assert (start["phase"], start["asked"], start["total"]) == ("listening", 0, None)
    assert (asking["phase"], asking["total"], asking["subnets"], asking["peers"]) == (
        "asking", 255, ["192.0.2.0/24"], 1)
    counts = [s["running"]["asked"] for s in told if s["running"] and s["running"]["phase"] == "asking"]
    assert counts == sorted(counts) and counts[-1] == 255
    assert len(counts) <= player._SCAN_STEPS + 2
    assert told[-2]["running"]["phase"] == "reading"
    end = told[-1]
    assert end["running"] is None
    last = end["last"]
    assert last["id"] == start["id"] and last["ended_at"] >= last["started_at"]
    assert (last["subnets"], last["peers"], last["asked"]) == (["192.0.2.0/24"], 1, 255)
    assert (last["renderers"], last["hqplayers"], last["failed"]) == (0, 0, False)
    assert player.get_outputs()["scan"] == end == player.scan_said()


def test_a_renderer_found_late_is_counted_as_it_answers_and_listed_at_the_end(lan, renderers):
    """The last address answers: the count says one answered as it does,
    the list shows the renderer only once the scan has read it — never a row
    the scan's end would take back — and the end says what it found."""
    shelf = renderers()
    lan.answers["192.0.2.200"] = ([("uuid:shelf-1::urn:x", shelf.location)], None)
    lan.held["192.0.2.200"] = threading.Event()
    scan = player._scan()
    # the count's last step before the held address: 39 of 40 (asked 249)
    lan.wait_for(lambda s: s["running"] and s["running"]["asked"] >= 249, "every other address asked")
    assert player.scan_said()["running"]["answered"] == 0
    assert _rows() == []
    lan.held["192.0.2.200"].set()
    scan.result(30)
    # told as it answered: the first state that says so says one, past every
    # count told while it was held
    first = next(s["running"] for s in lan.told if s["running"] and s["running"]["answered"])
    assert first["answered"] == 1 and first["asked"] >= 250
    assert lan.told[-1]["last"]["renderers"] == 1
    (row,) = _rows()
    assert (row["name"], row["location"], row["answering"]) == ("Shelf", shelf.location, True)


def test_a_second_page_joins_the_scan_under_way_and_draws_it_from_where_it_stands(lan):
    """A page opened mid-scan reads the scan under way from GET /outputs —
    the same scan, the count where it stands — and its own request joins
    it: one sweep, one end."""
    lan.held["192.0.2.100"] = threading.Event()
    first = player._scan()
    standing = lan.wait_for(lambda s: s["running"] and s["running"]["asked"] >= 200, "the sweep under way")
    seen = player.get_outputs()["scan"]
    assert seen["running"]["id"] == standing["running"]["id"]
    assert seen["seq"] >= standing["seq"] and seen["running"]["asked"] >= 200
    assert player._scan() is first
    lan.held["192.0.2.100"].set()
    first.result(30)
    assert len(lan.asked) == 255 and len(set(lan.asked)) == 255
    ends = [s for s in lan.told if s["running"] is None]
    assert len(ends) == 1 and ends[0]["last"]["id"] == seen["running"]["id"]


def test_a_scan_that_fails_says_so_at_its_end(lan, monkeypatch):
    async def broken(found, found_hqp, course):
        raise RuntimeError("the sweep broke")
    monkeypatch.setattr(player, "_unicast_sweep", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(player._scan_run())
    end = player.scan_said()
    assert end["running"] is None and end["last"]["failed"] is True
    assert end["last"]["renderers"] is None


def test_a_renderer_an_earlier_scan_found_stays_listed_as_not_answering_now(lan, renderers):
    """Found by one scan, asleep at the next (its app closed): still a row,
    answering no more — not gone with no word. Awake again, it answers."""
    phone = renderers(udn="uuid:phone-1", name="Phone")
    lan.answers["192.0.2.40"] = ([("uuid:phone-1::urn:x", phone.location)], None)
    assert _rows() == []                        # no scan has ended: nothing is known
    asyncio.run(player._scan_run())
    assert [(r["name"], r["answering"]) for r in _rows()] == [("Phone", True)]
    del lan.answers["192.0.2.40"]
    phone.sleep()
    asyncio.run(player._scan_run())
    assert [(r["name"], r["answering"]) for r in _rows()] == [("Phone", False)]
    assert lan.told[-1]["last"]["renderers"] == 0


def test_a_pinned_renderer_whose_search_answer_never_arrives_is_asked_where_it_is_known(lan, renderers):
    """The docker bridge passes no SSDP reply from an ephemeral port: the
    sweep hears nothing of the renderer, and the scan asks the address it is
    pinned at — it answers, so it is answering, not dimmed."""
    shelf = renderers()
    lan.store["output.dlna_pinned"] = [{"udn": shelf.udn, "location": shelf.location,
                                        "locations": [shelf.location], "name": "Shelf"}]
    asyncio.run(player._scan_run())
    (row,) = _rows()
    assert (row["pinned"], row["answering"]) == (True, True)
    assert lan.told[-1]["last"]["renderers"] == 1
    shelf.sleep()
    asyncio.run(player._scan_run())
    (row,) = _rows()
    assert (row["pinned"], row["answering"]) == (True, False)


def test_a_held_renderer_slow_to_wake_is_waited_for_and_one_found_once_is_not(lan, renderers, monkeypatch):
    """A KANN in Wi-Fi power-save answers seconds after the first packet: the
    renderer the node holds (pinned) is asked within the whole describe
    timeout, as the attach's probe waits for it; one an earlier scan alone
    found within the short one, so a sleeping phone holds no scan."""
    kann = renderers(udn="uuid:kann-1", name="KANN", slow=player._REMEMBERED_TIMEOUT_S + 0.5)
    phone = renderers(udn="uuid:phone-1", name="Phone", slow=player._REMEMBERED_TIMEOUT_S + 0.5)
    lan.store["output.dlna_pinned"] = [{"udn": kann.udn, "location": kann.location,
                                        "locations": [kann.location], "name": "KANN"}]
    monkeypatch.setattr(player, "_dlna_discovered", {phone.udn: {"udn": phone.udn, "name": "Phone",
                                                                 "location": phone.location}})
    asyncio.run(player._scan_run())
    assert {r["name"]: r["answering"] for r in _rows()} == {"KANN": True, "Phone": False}


def test_a_kept_renderer_is_a_row_at_once_and_its_reach_told_while_the_sweep_runs(lan, renderers):
    """B-369: after a restart the renderers the node keeps are rows before any
    scan has ended, neither answering nor not. The picker's scan asks each at
    once where it is known — its description, one fetch an address — and
    tells what answered among its words while the sweep still runs: the
    speaker answers; the phone whose app is closed does not; a device that
    answers at a kept address under another UDN is not the renderer kept
    there. The scan's end says the same."""
    speaker = renderers(udn="uuid:speaker-1", name="Speaker")
    phone = renderers(udn="uuid:phone-1", name="Phone")
    other = renderers(udn="uuid:other-1", name="Other")
    phone.sleep()
    lan.store["output.dlna_pinned"] = [
        {"udn": "UUID:SPEAKER-1", "name": "Speaker", "location": speaker.location, "locations": [speaker.location]},
        {"udn": phone.udn, "name": "Phone", "location": phone.location, "locations": [phone.location]},
        {"udn": "uuid:moved-1", "name": "Moved", "location": other.location, "locations": [other.location]}]
    assert [(r["name"], r["answering"]) for r in _rows()] == [("Speaker", None), ("Phone", None), ("Moved", None)]
    lan.held["192.0.2.9"] = threading.Event()
    scan = player._scan()
    said = lan.wait_for(lambda s: s["running"] and s["running"].get("kept"), "the kept renderers' reach told")
    assert said["running"]["kept"] == {"answered": ["uuid:speaker-1"],
                                       "asked": ["uuid:moved-1", "uuid:phone-1", "uuid:speaker-1"]}
    assert said["running"]["phase"] in ("listening", "asking") and player.scan_said()["running"]
    looked = {r["name"]: r["answering"] for r in _rows()}
    assert looked == {"Speaker": True, "Phone": False, "Moved": False}
    lan.held["192.0.2.9"].set()
    scan.result(30)
    # the scan described the device at the kept address too: a renderer of its own
    end = {r["name"]: r["answering"] for r in _rows()}
    assert end == {**looked, "Other": True}
    # A scan with no renderer kept asks none and tells no look
    lan.store["output.dlna_pinned"] = []
    told = len(lan.told)
    asyncio.run(player._scan_run())
    assert all(not (s["running"] or {}).get("kept") for s in lan.told[told:])


def test_the_kept_renderers_look_failing_fails_no_scan(lan, renderers, monkeypatch, caplog):
    """The early word is the look's own: its failure is said in the log and
    the scan ends as it would have, its renderers listed."""
    import logging

    async def broken(course):
        raise RuntimeError("the look broke")
    monkeypatch.setattr(player, "_look_kept", broken)
    shelf = renderers()
    lan.answers["192.0.2.40"] = ([(f"{shelf.udn}::urn:x", shelf.location)], None)
    with caplog.at_level(logging.WARNING, logger=player.logger.name):
        asyncio.run(player._scan_run())
    assert lan.told[-1]["last"]["failed"] is False and lan.told[-1]["last"]["renderers"] == 1
    assert any("early look failed" in r.message for r in caplog.records)


def test_a_scan_failing_while_its_look_runs_ends_with_the_look_and_keeps_no_word_of_it(lan, monkeypatch):
    """A scan that fails ends after its look (a press joining it meanwhile
    joins this failure, never a dead future), and the look's word goes
    with it: the rows fall back to what the last scan that ended said."""
    looked = []

    async def slow(course):
        with player._dlna_lock:
            player._dlna_looked = {"uuid:speaker-1": True}
        await asyncio.sleep(0.2)
        looked.append("ended")

    async def broken(course, look):
        raise RuntimeError("the sweep broke")
    monkeypatch.setattr(player, "_look_kept", slow)
    monkeypatch.setattr(player, "_scan_look", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(player._scan_run())
    assert looked == ["ended"]
    assert player._dlna_looked == {}
    assert lan.told[-1]["last"]["failed"] is True


def test_older_addresses_crowd_out_no_renderer_new_to_the_network():
    """Remembered addresses past the bound on hosts of their own: an answer
    from a host the node never knew is still described, and so is where each
    known renderer was last."""
    remembered = {f"http://198.51.100.{i}:80/old.xml" for i in range(1, player._LOCATIONS + 10)}
    current = frozenset({"http://198.51.100.7:80/old.xml"})
    chosen = player._scan_locations({("uuid:new", "x"): "http://192.0.2.77:80/d.xml"}, remembered, current)
    assert len(chosen) == player._LOCATIONS
    assert "http://192.0.2.77:80/d.xml" in chosen
    assert chosen[0] == "http://198.51.100.7:80/old.xml"


def test_every_address_of_a_held_renderer_is_described_past_a_flood_of_answers():
    """The UDN-claim rule refuses a claimant only where the held renderer
    answers at an address it is known at: each of those addresses — not only
    the last — is described, however many other devices answer."""
    found = {(f"uuid:x{i}", f"http://192.0.2.{i}:80/d.xml"): f"http://192.0.2.{i}:80/d.xml"
             for i in range(1, player._LOCATIONS + 10)}
    fallback = "http://198.51.100.5:49152/d.xml"
    held = frozenset({"http://198.51.100.4:49152/d.xml", fallback})
    chosen = player._scan_locations(found, set(held), frozenset({"http://198.51.100.4:49152/d.xml"}), held)
    assert fallback in chosen and len(chosen) == player._LOCATIONS


def test_so_many_renderers_no_scan_reaches_now_stay_the_most_lately_reached_first(lan, monkeypatch):
    """A renderer whose UDN changes (an app set up again) must not add a row
    at every scan for the process's life: of those an earlier scan reached
    and the last did not, the _UNREACHED_KEPT most lately reached stay."""
    gone = {f"uuid:gone-{i:02d}": {"udn": f"uuid:gone-{i:02d}", "name": f"Gone {i}",
                                   "location": f"http://127.0.0.1:1/gone-{i}.xml"}
            for i in range(player._UNREACHED_KEPT + 8)}
    monkeypatch.setattr(player, "_dlna_discovered", gone)
    asyncio.run(player._scan_run())
    kept = list(player._dlna_discovered)
    assert kept == list(gone)[-player._UNREACHED_KEPT:]
    assert {r["answering"] for r in _rows()} == {False}


def test_a_renderer_added_by_hand_while_a_scan_runs_is_answering_at_its_end(lan, renderers):
    """It answered its add: the scan under way, which did not reach it, does
    not call it not answering at its end."""
    shelf = renderers()
    lan.held["192.0.2.9"] = threading.Event()
    scan = player._scan()
    lan.wait_for(lambda s: s["running"] and s["running"]["phase"] == "asking", "the sweep under way")
    added = asyncio.run(player.add_device(player.AddDeviceRequest(address=shelf.location)))
    assert added["kind"] == "dlna"
    lan.held["192.0.2.9"].set()
    scan.result(30)
    (row,) = _rows()
    assert (row["pinned"], row["answering"]) == (True, True)


def test_an_address_forgotten_while_the_scan_describes_stays_forgotten_at_its_end(lan, renderers):
    """B-234: another device answers where a renderer was known, and its
    address is forgotten while a scan describes the renderer — the scan's
    end built its row from what it read before describing and put the
    address back, to be probed at every press again."""
    shelf = renderers()
    taken = "http://127.0.0.1:9/d.xml"
    lan.store["output.dlna_pinned"] = [{"udn": shelf.udn, "name": "Shelf", "location": shelf.location,
                                        "locations": [shelf.location, taken]}]
    shelf.gate = threading.Event()
    scan = player._scan()
    # asked twice: the kept renderer's look at the scan's start, and the
    # scan's own description of every address it is known at
    with shelf.told:
        assert shelf.told.wait_for(lambda: shelf.asks >= 2, 15), "the scan never described the renderer"
    player.forget_renderer_location(shelf.udn, taken)
    shelf.gate.set()
    scan.result(30)
    assert player._dlna_discovered[player.udn_key(shelf.udn)]["locations"] == [shelf.location]
    assert lan.store["output.dlna_pinned"][0]["locations"] == [shelf.location]


def test_a_renderer_forgotten_while_the_scan_describes_it_is_listed_again_only_by_a_later_scan(
        lan, renderers):
    """B-370: the scan under way reached the renderer before its Forget, and
    its end put it back — the owner saw it return seconds after he confirmed
    Forget, and the page's held place gave way under his finger. The next
    scan, which reaches it after the Forget, lists it again."""
    shelf = renderers()
    lan.answers["192.0.2.200"] = ([("uuid:shelf-1::urn:x", shelf.location)], None)
    lan.store["output.dlna_pinned"] = [{"udn": shelf.udn, "name": "Shelf", "location": shelf.location,
                                        "locations": [shelf.location]}]
    shelf.gate = threading.Event()
    scan = player._scan()
    with shelf.told:
        assert shelf.told.wait_for(lambda: shelf.asks >= 2, 15), "the scan never described the renderer"
    asyncio.run(player.dlna_remove(player.DlnaRemoveRequest(udn=shelf.udn)))
    shelf.gate.set()
    scan.result(30)
    assert _rows() == [] and lan.store["output.dlna_pinned"] == []
    player._scan().result(30)
    (row,) = _rows()
    assert (row["udn"], row.get("pinned", False), row["answering"]) == (player.udn_key(shelf.udn), False, True)


def test_a_renderer_forgotten_and_picked_again_while_the_scan_runs_is_reached_at_its_end(lan, renderers):
    """Kept again (a pick) after its Forget, the renderer the scan reached is
    listed as answering at the scan's end, not left out as forgotten."""
    shelf = renderers()
    record = {"udn": shelf.udn, "name": "Shelf", "location": shelf.location, "locations": [shelf.location]}
    lan.store["output.dlna_pinned"] = [record]
    shelf.gate = threading.Event()
    scan = player._scan()
    with shelf.told:
        assert shelf.told.wait_for(lambda: shelf.asks >= 2, 15), "the scan never described the renderer"
    asyncio.run(player.dlna_remove(player.DlnaRemoveRequest(udn=shelf.udn)))
    player.choose_renderer(record)
    shelf.gate.set()
    scan.result(30)
    (row,) = _rows()
    assert (row["pinned"], row["answering"]) == (True, True)


def test_a_renderer_added_by_hand_while_the_scan_describes_it_keeps_the_address_it_was_added_at(
        lan, renderers):
    """B-234: the hand-add's record of a renderer the scan reaches, made while
    it describes, was replaced at its end by the record read before."""
    shelf = renderers()
    lan.answers["192.0.2.40"] = ([(f"{shelf.udn}::urn:x", shelf.location)], None)
    asyncio.run(player._scan_run())
    tunnel = renderers(udn=shelf.udn, name="Shelf")     # the same renderer at a second address
    shelf.asked.clear()
    shelf.gate = threading.Event()
    scan = player._scan()
    assert shelf.asked.wait(15), "the scan never described the renderer"
    assert asyncio.run(player.add_device(player.AddDeviceRequest(address=tunnel.location)))["kind"] == "dlna"
    shelf.gate.set()
    scan.result(30)
    assert player._dlna_discovered[player.udn_key(shelf.udn)]["locations"] == [shelf.location, tunnel.location]
    # pinned by the add, its pin is moved to where the scan reached it too
    assert lan.store["output.dlna_pinned"][0]["locations"] == [shelf.location, tunnel.location]


def test_a_registered_hqplayer_the_last_scan_did_not_reach_is_not_answering_now(lan, monkeypatch):
    """Before any scan ends, its state is not known; a scan that does not
    reach it says it is not answering now; one that does, that it is."""
    monkeypatch.setattr(player, "_db_query", lambda *a, **k: [{
        "id": 7, "name": "box", "host": "192.0.2.7", "port": 4321,
        "product": "Signalyst HQPlayer Embedded 6", "synced": False,
        "files": 0, "measured": 0, "compared": 0}])

    class Link:
        def refuse(self):
            return None
    monkeypatch.setattr(player.hqp_link, "probing", lambda host, port: contextlib.nullcontext(Link()))
    monkeypatch.setattr(hqp_library, "resolve_endpoint", lambda host, port: (None, None, {}))

    def entry() -> dict:
        (e,) = player._hqplayer_entries()
        return e
    assert entry()["answering"] is None
    asyncio.run(player._scan_run())
    assert (entry()["seen"], entry()["answering"]) == (False, False)
    lan.answers["192.0.2.7"] = ([], {"name": "box", "product": "Signalyst HQPlayer Embedded 6"})
    asyncio.run(player._scan_run())
    assert (entry()["seen"], entry()["answering"]) == (True, True)
    assert lan.told[-1]["last"]["hqplayers"] == 1


def test_each_page_is_told_the_scans_state_by_name(monkeypatch):
    """Every page's stream is told `outputs` among the Library's words, with
    the scan's whole state — the page's one stream, no stream of its own."""
    from tests.test_library_stream import PHANTOMS, TERMS, Page
    monkeypatch.setattr(settings_router, "phantom_places", lambda: PHANTOMS)
    monkeypatch.setattr(settings_router, "terms_state", lambda: TERMS)
    trail = settings_router._GuidanceTrail()
    monkeypatch.setattr(settings_router, "_guidance_state", lambda: {"tasks": []})
    monkeypatch.setattr(settings_router, "_guidance", trail)
    monkeypatch.setattr(settings_router, "_library_streams", [])
    monkeypatch.setattr(settings_router, "_notices_state", lambda: {})
    monkeypatch.setattr(settings_router, "identity_event", lambda: {"status": None})
    state = {"boot": "test", "seq": 3, "running": {"id": 1, "phase": "asking", "asked": 12,
                                                   "total": 255, "answered": 0, "subnets": [],
                                                   "peers": 0, "started_at": "x"}, "last": None}
    monkeypatch.setattr(player, "_scan_said", state)

    async def run():
        pages = [await Page().open(), await Page().open()]
        for page in pages:
            await page.named("guidance")                     # the trail, at connect
        settings_router._tell_library_streams("outputs")
        for page in pages:
            assert await page.named("outputs") == state
        for page in pages:
            await page.close()
    try:
        asyncio.run(run())
    finally:
        trail.stop()
