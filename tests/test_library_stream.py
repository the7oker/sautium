"""The Library's words (routers/settings.py) and what wakes them (B-138), on
the page's one stream, /api/events (routers/player.py; B-224).

Until 2026-11-24 every NOTIFY on sautium_identity and sautium_notices woke
the stream, the load meter said its band changes on sautium_identity — one
nearly every two-second sample under any activity — and the page asked
GET /api/settings/guidance at every wake. Now each channel wakes the readers
of what changed, the load has a channel of its own that reaches the stream as
a named event, and the guidance trail is computed once a wake for every
stream and said only when its set changed.

The page's stream is driven as the server drives it, its other messages
passed over; the trail's rules, the notices and the identity are stood in for
(no database here).
"""

import asyncio
import contextlib
import json
import sys
import threading
import time

import pytest

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

settings_router = pytest.importorskip("routers.settings")

WAKE = ("wake", None)
# The switches of music beyond the library a connect is told (its own read of
# the settings, stood in for here)
PHANTOMS = {"enabled": True, "radio_streamed": False, "places": {}, "shown": {}}
# the network's terms as a connect says them: answered, so no sheet asks
TERMS = {"version": 1, "accepted": [], "not_now": 1, "ask": False}


class Note:
    def __init__(self, channel: str, payload: str = "") -> None:
        self.channel, self.payload = channel, payload


@pytest.fixture
def trail(monkeypatch):
    """A trail of its own over rules the test sets: `trail.rules` is what
    _guidance_state finds now, `trail.computed` how often it was asked."""
    trail = settings_router._GuidanceTrail()
    trail.rules, trail.computed = ["audio_output"], 0

    def state():
        trail.computed += 1
        return {"tasks": list(trail.rules)}
    monkeypatch.setattr(settings_router, "_guidance_state", state)
    monkeypatch.setattr(settings_router, "_guidance", trail)
    monkeypatch.setattr(settings_router, "_library_streams", [])
    monkeypatch.setattr(settings_router, "_notices_state", lambda: {})
    monkeypatch.setattr(settings_router, "identity_event", lambda: {"status": None})
    monkeypatch.setattr(settings_router, "phantom_places", lambda: PHANTOMS)
    monkeypatch.setattr(settings_router, "terms_state", lambda: TERMS)
    yield trail
    trail.stop()


class Page:
    """One page's stream, read word by word of the Library's."""

    async def open(self) -> "Page":
        """Connected: the connect's wake read, the name the node gave the
        connection, what the node is with the folder its console
        commands are said in, the switches of music beyond the library, the
        network's terms and the key of the owner's files."""
        from routers import player as player_router
        self.events = (await player_router.events_stream(tab=None)).body_iterator
        self.words: list = []
        assert await self.next() == WAKE
        self.id = (await self.named("stream"))["id"]
        self.console = await self.named("console")
        assert await self.named("phantoms") == PHANTOMS
        assert await self.named("terms") == TERMS
        self.owned = await self.named("owned")
        return self

    async def next(self) -> tuple:
        """The next of the Library's words, (event, data); the page's other messages passed over."""
        while not self.words:
            chunk = await asyncio.wait_for(self.events.__anext__(), 5)
            for frame in chunk.split("\n\n"):
                if frame.startswith("data: "):
                    message = json.loads(frame[len("data: "):])
                    if message["t"] == "library":
                        self.words.append((message["d"]["event"], message["d"]["data"]))
        return self.words.pop(0)

    async def named(self, event: str) -> dict:
        said, data = await self.next()
        assert said == event, (said, data)
        return data

    async def nothing_more(self) -> None:
        """Whatever the stream was owed has been said: a wake sent now is the
        next thing it says."""
        settings_router._tell_library_streams("wake")
        assert await self.next() == WAKE

    async def shows_load(self, on: bool, seq: int) -> dict:
        return await asyncio.to_thread(settings_router.put_stream_load,
                                       settings_router.StreamLoad(stream=self.id, on=on, seq=seq))

    async def close(self) -> None:
        await self.events.aclose()


def _load(headroom: float) -> str:
    return json.dumps({"load": {"headroom": headroom, "dormant": True}, "gate": None})


# -- each channel wakes its own readers ------------------------------------------

@pytest.mark.parametrize("channel, woken", [
    ("sautium_identity", ["identity", "trail"]),
    ("sautium_notices", ["notices", "trail"]),
    ("sautium_load", ["streams: load"]),
])
def test_a_notify_wakes_the_readers_of_its_channel_and_no_others(trail, monkeypatch, channel, woken):
    """The identity's and the notices' subscribers are the page's event
    stream's; the trail reads both, so it is computed again; neither is a
    wake of the Library stream, and the load is no wake of anything."""
    heard = []
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: heard.append("library"))
    monkeypatch.setattr(settings_router, "notify_identity_subscribers", lambda: heard.append("identity"))
    monkeypatch.setattr(settings_router, "notify_notice_subscribers", lambda: heard.append("notices"))
    monkeypatch.setattr(settings_router, "_tell_library_streams",
                        lambda kind: heard.append(f"streams: {kind}"))
    monkeypatch.setattr(trail, "moved", lambda: heard.append("trail"))
    settings_router._on_sync_notify([Note(channel, _load(0.9))])
    assert heard == woken


@pytest.mark.parametrize("channel", ["sautium_sync_done", "sautium_library"])
def test_a_syncs_end_and_an_imports_records_move_the_figures_and_then_wake_the_library(monkeypatch, channel):
    """library_counts' listener alone hears them: the Library's figures
    marked moved before the wake, so the page's read counts them."""
    import library_counts
    order = []
    figures = settings_router._library_counts
    monkeypatch.setattr(figures, "moved", lambda: order.append("moved"))
    monkeypatch.setattr(settings_router._phantom_counts, "moved", lambda: None)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: order.append("library"))
    assert channel in library_counts.CHANNELS and channel not in settings_router._sync_listener.channels
    library_counts._heard([Note(channel, "")])
    assert order == ["moved", "library"]


def test_the_listener_hears_the_loads_channel():
    assert "sautium_load" in settings_router._sync_listener.channels
    from desktop.p2p import load_meter
    assert load_meter.CHANNEL == "sautium_load"
    assert json.loads(load_meter.message({"headroom": 0.4}, {"mode": "shadow"})) == {
        "load": {"headroom": 0.4}, "gate": {"mode": "shadow"}}


def test_a_library_wake_has_the_trail_computed_again(trail):
    assert not trail._moved.is_set()
    settings_router.notify_library_subscribers()
    assert trail._moved.is_set()


# -- the stream ------------------------------------------------------------------

# -- the load: to the connection whose page shows it ------------------------------

@pytest.fixture
def stored(monkeypatch):
    """What the meter stored (user_settings['p2p.load']) and the gate's own
    snapshot, as the node reads them while it has heard no band change."""
    monkeypatch.setattr(settings_router, "_load_said", None)
    monkeypatch.setattr(settings_router, "_read",
                        lambda key: {"headroom": 1.0, "dormant": True} if key == "p2p.load" else None)
    monkeypatch.setattr(settings_router, "_gate_snapshot", lambda: {"mode": "shadow"})


def _band(headroom: float) -> dict:
    return {"load": {"headroom": headroom, "dormant": True}, "gate": None}


def test_a_connection_that_did_not_ask_is_sent_no_load(trail, stored):
    """Every open page but the one on the Sync screen: band change after
    band change, and nothing comes down its stream."""
    async def scenario():
        page = await Page().open()
        assert (await page.named("guidance"))["tasks"] == ["audio_output"]
        computed = trail.computed
        assert trail._moved.is_set()        # the first connection's own move (open_library_stream)
        trail._moved.clear()
        for headroom in (0.9, 0.7, 0.5):
            settings_router._on_sync_notify([Note("sautium_load", _load(headroom))])
        await page.nothing_more()
        assert trail.computed == computed and not trail._moved.is_set()   # no wake of anything
        await page.close()
    asyncio.run(scenario())


def test_a_connection_that_asks_is_sent_the_load_at_once_and_at_each_change(trail, stored):
    async def scenario():
        page, other = await Page().open(), await Page().open()
        for one in (page, other):
            await one.named("guidance")
        assert page.id != other.id
        # the screen opens between two band changes: what the node stored, at once
        assert await page.shows_load(True, seq=1) == {"on": True}
        assert await page.named("load") == {"load": {"headroom": 1.0, "dormant": True}, "gate": {"mode": "shadow"}}
        # two band changes heard in one burst: the newest is what the screen shows
        settings_router._on_sync_notify([Note("sautium_load", _load(0.9)), Note("sautium_load", _load(0.7))])
        assert await page.named("load") == _band(0.7)
        settings_router._on_sync_notify([Note("sautium_load", _load(0.6))])
        assert await page.named("load") == _band(0.6)
        await page.nothing_more()
        await other.nothing_more()                          # the page beside it: not one of them
        # a second page asks: the last band heard, at once
        assert await other.shows_load(True, seq=1) == {"on": True}
        assert await other.named("load") == _band(0.6)
        await page.close()
        await other.close()
    asyncio.run(scenario())


def test_a_connection_that_takes_its_interest_back_or_drops_is_sent_no_more(trail, stored):
    async def scenario():
        page = await Page().open()
        await page.named("guidance")
        await page.shows_load(True, seq=1)
        await page.named("load")
        # the screen leaves
        assert await page.shows_load(False, seq=2) == {"on": False}
        settings_router._on_sync_notify([Note("sautium_load", _load(0.4))])
        await page.nothing_more()
        # a word made before that one and arriving after it changes nothing
        assert await page.shows_load(True, seq=1) == {"on": False}
        settings_router._on_sync_notify([Note("sautium_load", _load(0.3))])
        await page.nothing_more()
        # back on the screen, then off it before the node's answer went out: the answer is not sent
        await page.shows_load(True, seq=3)
        await page.shows_load(False, seq=4)
        await page.nothing_more()
        # the connection drops with its interest
        await page.shows_load(True, seq=5)
        await page.named("load")
        gone = page.id
        await page.close()
        assert settings_router._library_streams == []
        settings_router._on_sync_notify([Note("sautium_load", _load(0.2))])      # reaches nobody, raises nothing
        with pytest.raises(settings_router.HTTPException) as refused:
            settings_router.put_stream_load(settings_router.StreamLoad(stream=gone, on=True, seq=6))
        assert refused.value.status_code == 404
    asyncio.run(scenario())


def test_the_interest_names_a_connection_as_the_node_names_them():
    for name in ("", "abc", "g" * 16, "A" * 16, "0" * 17, "../" + "0" * 13):
        with pytest.raises(ValueError):
            settings_router.StreamLoad(stream=name, on=True, seq=1)
    with pytest.raises(ValueError):
        settings_router.StreamLoad(stream="0" * 16, on=True, seq=0)


def test_the_stream_says_the_trail_at_connect_and_when_its_set_changes(trail):
    async def scenario():
        page = await Page().open()
        first = await page.named("guidance")
        assert first["tasks"] == ["audio_output"] and first["run"] == trail._id

        # a wake that changes nothing: the wake, the computation, no word of the trail
        settings_router.notify_library_subscribers()
        assert await page.next() == WAKE
        computed = trail.computed
        await asyncio.to_thread(trail.compute)
        assert trail.computed == computed + 1
        await page.nothing_more()

        # a task appears with a notice: no Library wake, and the trail said once
        trail.rules.append("support_request")
        settings_router._on_sync_notify([Note("sautium_notices")])
        assert trail._moved.is_set()
        await asyncio.to_thread(trail.compute)
        appeared = await page.named("guidance")
        assert appeared["tasks"] == ["audio_output", "support_request"] and appeared["seq"] > first["seq"]

        # a task goes with the identity's state
        trail.rules.remove("audio_output")
        settings_router._on_sync_notify([Note("sautium_identity")])
        await asyncio.to_thread(trail.compute)
        gone = await page.named("guidance")
        assert gone["tasks"] == ["support_request"] and gone["seq"] > appeared["seq"]

        # a page that connects now is told what stands
        other = await Page().open()
        assert (await other.named("guidance"))["tasks"] == ["support_request"]
        # ... and the first page hears nothing of that connect's computation
        await page.nothing_more()
        await page.close()
        await other.close()
        assert settings_router._library_streams == []
    asyncio.run(scenario())


def test_a_connect_is_told_what_the_trail_said_without_waiting_for_a_computation(trail):
    """The trail's compute holds its lock, which a burst of wakes keeps busy;
    the page's whole stream waited for it at every connect. What the trail
    last said stands until its thread says a change, so a connect after the
    first is told that and computes nothing (review round 1, L5)."""
    async def scenario():
        first = await Page().open()
        await first.named("guidance")
        computed = trail.computed
        trail._lock.acquire()                   # a computation under way elsewhere
        try:
            second = await Page().open()
            assert (await second.named("guidance"))["tasks"] == ["audio_output"]
        finally:
            trail._lock.release()
        assert trail.computed == computed
        await first.close()
        await second.close()
    asyncio.run(scenario())


def test_a_stream_stands_when_its_connect_cannot_compute_the_trail(trail, monkeypatch, caplog):
    """The database away at a connect: the stream wakes its page as before,
    and the trail is said at the first computation that succeeds."""
    async def scenario():
        failing = True

        def state():
            if failing:
                raise RuntimeError("no database")
            return {"tasks": ["music_folder"]}
        monkeypatch.setattr(settings_router, "_guidance_state", state)
        page = await Page().open()
        settings_router.notify_library_subscribers()
        assert await page.next() == WAKE
        failing = False
        await asyncio.to_thread(trail.compute)
        assert (await page.named("guidance"))["tasks"] == ["music_folder"]
        await page.close()
    asyncio.run(scenario())
    assert "not computed for a stream's connect" in caplog.text


# -- the answers' order ----------------------------------------------------------

def test_every_answer_is_numbered_in_the_order_it_was_computed(trail, monkeypatch):
    """The first read, a "seen" and the stream's word may reach a page in any
    order: each carries the computation's number, and the route that changes
    the trail says it to the streams too."""
    store = {}
    monkeypatch.setattr(settings_router, "_write", store.__setitem__)

    async def scenario():
        page = await Page().open()
        connect = await page.named("guidance")
        read = await asyncio.to_thread(settings_router.get_guidance)
        assert read["tasks"] == ["audio_output"] and read["seq"] > connect["seq"]
        assert read["run"] == connect["run"]
        trail.rules.clear()                                    # what the visit retires
        seen = await asyncio.to_thread(settings_router.post_guidance_seen, "audio_output")
        assert store == {"guidance.audio_output_seen": True}
        assert seen["tasks"] == [] and seen["seq"] > read["seq"]
        assert await page.next() == WAKE                       # the write's own wake
        assert await page.named("guidance") == seen
        await page.close()
    asyncio.run(scenario())


# -- the trail's thread ----------------------------------------------------------

def _settled(trail) -> None:
    """The thread took the last `moved`."""
    deadline = time.monotonic() + 5
    while trail._moved.is_set():
        assert time.monotonic() < deadline, "the trail's thread never took its wake"
        time.sleep(0.005)


def test_one_computation_serves_a_burst_of_wakes(trail, monkeypatch):
    monkeypatch.setattr(trail, "PACE_S", 0.01)
    monkeypatch.setattr(settings_router, "_library_streams", [type("S", (), {"owe": lambda self, kind: None})()])
    entered, release, again = threading.Event(), threading.Event(), threading.Event()

    def state():
        trail.computed += 1
        if trail.computed == 1:
            entered.set()
            assert release.wait(5)
        else:
            again.set()
        return {"tasks": []}
    monkeypatch.setattr(settings_router, "_guidance_state", state)
    trail.start()
    trail.moved()
    assert entered.wait(5)
    for _ in range(12):                 # an enrichment's first second, while the first computation runs
        trail.moved()
    release.set()
    assert again.wait(5)
    _settled(trail)
    trail.stop()
    assert trail.computed == 2


def test_with_no_page_open_nothing_is_computed(trail):
    trail.start()
    trail.moved()
    _settled(trail)
    trail.stop()
    assert trail.computed == 0


def test_what_moved_while_no_page_was_open_reaches_the_next_page(trail, monkeypatch):
    """The only page leaves (a phone put away), the trail moves meanwhile and
    is computed for nobody; the page that connects next is told the change
    — its connect says what the trail said last, and the first connection
    after the gap has the trail's thread compute it (review round 2, M1)."""
    monkeypatch.setattr(trail, "PACE_S", 0.01)
    # The first page's connect moves the trail, and its thread computes while
    # the page is open: the page leaves once that computation is done, or a
    # thread late under load reads the release below and says it before the
    # gap (a full suite's red, SUITE-FLAKES-1). The next page's connect moves
    # it too, and reads what it said last only after its own reads off the
    # loop (the console's place, the phantoms' switches): a thread prompt
    # there computed first, and that connect said the change itself — right
    # for a page, but not the order this test reads. The thread computes once
    # the connect's word is read (LAB-FLAKES-2: red again under the lab's load)
    connect_taken, compute = threading.Event(), trail.compute
    gap_over, said_last = threading.Event(), threading.Event()

    def computed():
        on_thread = threading.current_thread() is trail._thread
        if on_thread and gap_over.is_set():
            said_last.wait(5)
        answer = compute()
        if on_thread:
            connect_taken.set()
        return answer
    monkeypatch.setattr(trail, "compute", computed)
    trail.start()

    async def scenario():
        first = await Page().open()
        assert (await first.named("guidance"))["tasks"] == ["audio_output"]
        assert await asyncio.to_thread(connect_taken.wait, 5)
        await first.close()
        trail.rules.append("update")                     # a release offered overnight
        trail.moved()
        await asyncio.to_thread(_settled, trail)
        computed = trail.computed
        gap_over.set()
        back = await Page().open()
        assert (await back.named("guidance"))["tasks"] == ["audio_output"]     # what it said last
        said_last.set()
        assert (await back.named("guidance"))["tasks"] == ["audio_output", "update"]
        assert trail.computed == computed + 1
        await back.close()
    try:
        asyncio.run(scenario())
    finally:
        trail.stop()


def test_a_computation_that_fails_is_said_and_the_next_wake_computes(trail, monkeypatch, caplog):
    monkeypatch.setattr(trail, "PACE_S", 0.01)
    told = []
    monkeypatch.setattr(settings_router, "_library_streams",
                        [type("S", (), {"owe": lambda self, kind: told.append(kind)})()])
    done = threading.Event()

    def state():
        trail.computed += 1
        if trail.computed == 1:
            raise RuntimeError("no database")
        done.set()
        return {"tasks": ["support_request"]}
    monkeypatch.setattr(settings_router, "_guidance_state", state)
    trail.start()
    trail.moved()
    _settled(trail)
    trail.moved()
    assert done.wait(5)
    trail.stop()
    assert "The guidance trail was not computed" in caplog.text
    assert told == ["guidance"] and trail.said["tasks"] == ["support_request"]


# -- the page's search session (MODELS-ON-DEMAND-1) -------------------------------------

@pytest.fixture
def models(monkeypatch):
    """model_cache with nothing loaded and no load really started: the kicks
    are recorded; a hardware profile with the translator."""
    import hardware_profile
    import model_cache
    for name, value in (("_cache", {}), ("_load_events", {}), ("_owed", set()),
                        ("_holds", {m: [] for m in model_cache.MODELS}), ("_kept", False)):
        monkeypatch.setattr(model_cache, name, value)
    kicked = []
    monkeypatch.setattr(model_cache, "kick_load", kicked.append)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="full", source="auto", device="cpu", accel_name=None, accel_memory_gb=8.0,
        ram_gb=16.0, cores=4, models="on"))
    model_cache.kicked = kicked
    yield model_cache
    del model_cache.kicked


def test_a_pages_ai_search_holds_its_models_from_its_word_to_its_next(trail, models):
    async def scenario():
        page, other = await Page().open(), await Page().open()
        for one in (page, other):
            await one.named("guidance")

        def say(scope, seq, non_ascii=False):
            return asyncio.to_thread(settings_router.put_stream_models, settings_router.StreamModels(
                stream=page.id, scope=scope, non_ascii=non_ascii, seq=seq))
        # the Sound chip: its models held and loaded while the person types, the state sent at once
        assert (await say("sound", 1))["said"]
        assert models.kicked == ["clap", "enrichment"]
        assert models.holders("clap") == models.holders("text") == ["a sound search on a page"]
        assert await page.named("models") == {"loaded": [], "loading": []}
        # a change of the models' state reaches the page that asked, no other
        settings_router._models_changed()
        assert await page.named("models") == {"loaded": [], "loading": []}
        await other.nothing_more()
        assert await page.next() == WAKE                    # nothing_more's wake reaches every page
        # a non-English query: the translator joins the session
        await say("sound", 2, non_ascii=True)
        assert models.kicked[-1] == "translate" and models.holders("translate") == ["a sound search on a page"]
        await page.named("models")
        # another scope: the new session's models held before the old one's end
        await say("bio", 3)
        assert models.holders("text") == ["a bio search on a page"]
        assert models.holders("clap") == models.holders("translate") == []
        await page.named("models")
        # a word made before that one and arriving after it changes nothing
        assert not (await say("lyrics", 2))["said"]
        assert models.holders("text") == ["a bio search on a page"]
        # the screen left (or the page hidden): no session, no more `models`
        await say(None, 4)
        assert models.holders("text") == []
        settings_router._models_changed()
        await page.nothing_more()
        # back in an AI scope, then the connection drops: its session goes with it
        await say("lyrics", 5)
        await page.named("models")
        assert models.holders("text") == ["a lyrics search on a page"]
        await page.close()
        assert models.holders("text") == []
        await other.close()
    asyncio.run(scenario())


def test_where_no_model_runs_a_word_holds_and_loads_nothing(trail, models, monkeypatch):
    import hardware_profile
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="lite", source="auto", device="cpu", accel_name=None, accel_memory_gb=4.0,
        ram_gb=4.0, cores=4, models="off"))

    async def scenario():
        page = await Page().open()
        await page.named("guidance")
        await asyncio.to_thread(settings_router.put_stream_models, settings_router.StreamModels(
            stream=page.id, scope="sound", seq=1))
        assert models.kicked == [] and all(models.holders(m) == [] for m in models.MODELS)
        await page.close()
    asyncio.run(scenario())


def test_the_session_names_a_connection_and_a_scope_as_the_node_names_them():
    for scope in ("names", "mb", "SOUND", "sound;"):
        with pytest.raises(ValueError):
            settings_router.StreamModels(stream="0" * 16, scope=scope, seq=1)
    with pytest.raises(ValueError):
        settings_router.StreamModels(stream="g" * 16, scope="bio", seq=1)


# -- the AI screen's words ride it by name (WEB-FIXES-1, B-218) -------------------

def test_the_ai_screens_words_reach_every_page_by_name(trail, monkeypatch):
    """A CLI agent's sign-in moving — and ending — and an AI canonization
    run are said on this stream, payload-free, to every page; the screen reads its state
    again. A run's events heard in one burst are one word."""
    import types
    run = types.ModuleType("canon.ai_canon")
    run.ai_canonize_stream = lambda **kw: iter([
        {"event": "start", "total": 2, "model": "m"},
        {"event": "batch", "processed": 2, "canonized": 1, "skipped": 1, "unsure": 0, "guard_rejected": 0,
         "errors": 0, "items": []},
        {"event": "done"}])
    run.land_approved = lambda artists: 0
    monkeypatch.setitem(sys.modules, "canon.ai_canon", run)
    monkeypatch.setattr(settings_router, "_aicanon", dict(settings_router._aicanon))
    import claude_code
    monkeypatch.setattr(claude_code, "get_state", lambda fresh=False: "not_authed")
    monkeypatch.setattr(settings_router, "_diag_observe_agent", lambda agent, state: None)

    async def scenario():
        pages = [await Page().open(), await Page().open()]
        for page in pages:
            await page.named("guidance")
        settings_router._signin_changed("claude", {"running": True})
        for page in pages:
            assert await page.named("claude") == {}
        settings_router._signin_changed("codex", {"running": True})
        for page in pages:
            assert await page.named("codex") == {}
        # the sign-in's exit (completed, failed, timed out): said too, the verdict read
        settings_router._signin_changed("claude", {"running": False})
        for page in pages:
            assert await page.named("claude") == {}
        await asyncio.to_thread(settings_router._aicanon_worker, None)
        for page in pages:
            # what the batch canonized moved the Library's figures (library_counts): a wake first
            assert await page.next() == WAKE
            assert await page.named("canonization") == {}
        for page in pages:
            await page.nothing_more()     # its wake is said to every page: one wake owed, read once
        for page in pages:
            await page.close()
    asyncio.run(scenario())



def test_a_listener_that_stopped_is_said_to_every_page_in_process(trail, monkeypatch):
    """B-379: a listener's stop (db_pool.listen_stopped — a channel dropped,
    a loop ended) is told to every page by name, payload-free: This machine
    reads its state again. Told in-process, never by a NOTIFY — the sync
    listener, which hears the notices' channel, is one that can stop."""
    import db_pool
    moved = []
    monkeypatch.setattr(trail, "moved", lambda: moved.append(True))

    async def scenario():
        pages = [await Page().open(), await Page().open()]
        for page in pages:
            await page.named("guidance")
        before = len(moved)
        await asyncio.to_thread(db_pool.listen_stopped, "sync-sse-listener", ["sautium_notices"],
                                RuntimeError("a handler's bug"))
        assert len(moved) == before + 1     # the trail, which leads to the restart, computed again
        for page in pages:
            assert await page.named("listeners") == {}
        for page in pages:
            await page.nothing_more()

        for page in pages:
            await page.close()
    asyncio.run(scenario())
    assert settings_router._listen_stopped_said in db_pool._stopped_hooks


@pytest.fixture
def aicanon(monkeypatch):
    """The AI canon job over a stream the test scripts (`aicanon.script`:
    one list of events per run, a callable run while the run goes, with the
    run's arguments in `aicanon.kw`), the runs it would start recorded in
    `aicanon.started` instead of spawned, each with whether it is the
    owner's; the picks he applied that wait are `aicanon.approved`'s
    artists, landed first in each run (`aicanon.landed`) or, the tier's
    switch off, alone (`aicanon.landing`); the algorithmic canon's release
    starts the next run on the caller's thread."""
    import types
    import canon
    job = types.SimpleNamespace(runs=[], started=[], script=[], kw=None, approved=set(), landed=[], landing=[])

    def stream(**kw):
        job.runs.append((kw["since"], kw["artists"], kw["on_wait"] is not None))
        job.kw = kw
        events = job.script.pop(0) if job.script else [{"event": "done"}]
        for ev in events:
            if callable(ev):
                ev()
            else:
                yield ev
    run = types.ModuleType("canon.ai_canon")
    run.ai_canonize_stream = stream
    run.approved_artists = lambda ids=None: sorted(set(ids or ()) & job.approved)
    run.land_approved = lambda artists=None: job.landed.append(artists) or 0
    monkeypatch.setitem(sys.modules, "canon.ai_canon", run)
    monkeypatch.setattr(settings_router, "_aicanon", dict(settings_router._aicanon))
    monkeypatch.setattr(settings_router, "_aicanon_asks", settings_router._AiCanonAsks())
    monkeypatch.setattr(settings_router, "_aicanon_owed", set())
    monkeypatch.setattr(settings_router, "_aicanon_should_run", lambda: True)
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda *a: None)
    monkeypatch.setattr(settings_router, "_aicanon_spawn", job.started.append)
    monkeypatch.setattr(settings_router, "_owner_picks_spawn", job.landing.append)
    monkeypatch.setattr(canon, "_on_algo_released", {"ai_canon": settings_router._aicanon_next})
    monkeypatch.setattr(canon, "_dump_lock_held", contextlib.contextmanager(lambda: (yield True)))
    return job


def _go(job, run):
    """Run what was spawned as the worker would, the job marked running."""
    settings_router._aicanon["running"] = True
    settings_router._aicanon_worker(*run)


def test_what_is_asked_while_a_run_goes_runs_after_it_and_nothing_is_lost(aicanon):
    """AI-CANON-2: single-flight, and every ask made while a run goes is
    merged into what runs after it, in the same worker — artists
    MusicBrainz's answers woke, a scan's new files (the earliest `since`);
    once the worker has ended, an ask starts a worker of its own."""
    aicanon.script = [[lambda: (settings_router.start_aicanon_job(artists={"b"}),
                                settings_router.start_aicanon_job(since=5),
                                settings_router.start_aicanon_job(since=3)), {"event": "done"}]]
    assert settings_router.start_aicanon_job(artists={"a"})
    assert aicanon.started == [(None, ["a"], False)]

    _go(aicanon, aicanon.started[0])

    assert aicanon.runs == [(None, ["a"], False), (3, None, False), (None, ["b"], False)]
    assert settings_router._aicanon["running"] is False
    assert settings_router.start_aicanon_job()
    assert aicanon.started[-1] == (None, None, False)


def test_a_run_over_the_whole_residue_takes_what_it_covers_and_never_the_owners_asks(aicanon):
    """The whole residue covers the new files and the woken artists asked
    meanwhile — but not an artist the owner's run is owed, which keeps its
    own run (a run of the tier's own would not run it with the tier off)."""
    aicanon.script = [[lambda: (settings_router.start_aicanon_job(artists={"b"}),
                                settings_router.start_aicanon_job(since=3),
                                settings_router._aicanon_owed.add("o"),
                                settings_router.start_aicanon_job(artists={"o"}),
                                settings_router.start_aicanon_job()), {"event": "done"}]]
    _go(aicanon, (None, ["a"]))
    assert aicanon.runs == [(None, ["a"], False), (None, None, False), (None, ["o"], True)]


def test_names_an_owners_run_left_waiting_run_when_their_answers_come_whatever_the_switch(aicanon, monkeypatch):
    """The owner's run (forced past the tier's switch) leaves names waiting
    for MusicBrainz's answers — owed from the moment each goes waiting, so
    answers arriving while the run still goes are not lost; their arrival
    runs them as that run would have. A name an automatic run left waiting
    stays quiet while the tier is off, in the same wake too."""
    monkeypatch.setattr(settings_router, "_aicanon_should_run", lambda: False)
    aicanon.script = [[lambda: aicanon.kw["on_wait"]("w"),
                       lambda: settings_router.start_aicanon_job(artists={"w", "x"}), {"event": "done"}]]
    _go(aicanon, (None, None, True))
    assert aicanon.runs == [(None, None, True), (None, ["w"], True)]

    _go(aicanon, (None, None))
    assert aicanon.kw["on_wait"] is None and not settings_router._aicanon_owed
    assert not settings_router.start_aicanon_job(artists={"v"})


def test_a_run_held_for_the_music_or_the_hours_says_why_under_its_strip(aicanon, monkeypatch):
    """B-296: what the run's hold says is the job's `held` while it waits,
    said to every page as the run's events are; the hold's end clears it."""
    told, seen = [], []
    monkeypatch.setattr(settings_router, "_tell_library_streams", told.append)
    line = "Waits for the quiet hours to end at 08:00"
    aicanon.script = [[lambda: aicanon.kw["said"](line), lambda: seen.append(settings_router._aicanon["held"]),
                       lambda: aicanon.kw["said"](None), lambda: seen.append(settings_router._aicanon["held"]),
                       {"event": "done"}]]
    _go(aicanon, (None, ["a"]))
    assert seen == [line, None]
    assert told[:2] == ["canonization", "canonization"]


def test_a_run_the_algorithmic_canon_preempted_runs_again_when_it_lets_go(aicanon):
    """A run yields to the algorithmic canon and puts its own ask back —
    woken artists, the whole residue alike; it runs when the last
    algorithmic run lets go (canon.on_algo_released, an event, never a
    timer), or at once when it let go before the worker looked. Asked while
    the algorithmic canon holds, a run waits for it to let go."""
    import canon
    aicanon.script = [[{"event": "done", "yielded": True}]]
    with canon.algo_canon():
        _go(aicanon, (None, ["a"]))
        assert aicanon.started == [] and settings_router._aicanon["running"] is False
        assert "algorithmic canon came first" in settings_router._aicanon["stopped"]
        assert not settings_router.start_aicanon_job(force=True)
        assert aicanon.started == []
    assert aicanon.started == [(None, None, True)]
    assert settings_router._aicanon_asks.artists == {}

    aicanon.script = [[{"event": "done", "yielded": True}], [{"event": "done"}]]
    _go(aicanon, (None, None, True))
    assert aicanon.runs[-2:] == [(None, None, True), (None, None, True)]


def test_a_failed_run_is_said_and_what_was_asked_meanwhile_still_runs(aicanon, caplog):
    def fail():
        settings_router.start_aicanon_job(artists={"b"})
        raise RuntimeError("database gone")
    aicanon.script = [[fail]]
    with caplog.at_level("ERROR"):
        _go(aicanon, (None, None))
    assert aicanon.runs == [(None, None, False), (None, ["b"], False)]
    assert "ai_canon run failed" in caplog.text


def test_the_tiers_gate_closed_drops_only_the_asks_the_owner_did_not_make():
    asks = settings_router._AiCanonAsks()
    asks.add()
    asks.add(since=3)
    asks.add(artists=["a"])
    asks.add(artists=["o"], forced=True)
    assert asks.take(False) == (None, ["o"], True)
    assert asks.take(False) is None and not asks.pending()


def test_a_pick_the_owner_applied_that_waits_lands_with_no_model_when_the_tier_is_off(aicanon, monkeypatch):
    """AI-CANON-UNSURE-1: the arrival that wakes an artist whose applied pick
    waits lands it — read off the memo, restarts and all. With the tier's
    switch off it lands alone, no run and no model; the woken artists his
    yes is not on stay quiet. With the switch on a run of them lands it
    first, then asks what it asks."""
    aicanon.approved = {"p"}
    monkeypatch.setattr(settings_router, "_aicanon_should_run", lambda: False)
    assert not settings_router.start_aicanon_job(artists={"p", "x"})
    assert aicanon.started == [] and aicanon.landing == [["p"]]

    monkeypatch.setattr(settings_router, "_aicanon_should_run", lambda: True)
    assert settings_router.start_aicanon_job(artists={"p"})
    assert aicanon.started == [(None, ["p"], False)]
    _go(aicanon, aicanon.started[0])
    assert aicanon.landed == [["p"]] and aicanon.runs == [(None, ["p"], False)]


def test_a_release_callback_that_fails_is_its_own_failure(monkeypatch, caplog):
    import canon
    monkeypatch.setattr(canon, "_dump_lock_held", contextlib.contextmanager(lambda: (yield True)))
    ran = []

    def broken():
        raise RuntimeError("broken")
    monkeypatch.setattr(canon, "_on_algo_released", {"broken": broken, "next": lambda: ran.append(1)})
    with caplog.at_level("ERROR"):
        with canon.algo_canon():
            pass
    assert ran == [1] and "on_algo_released broken failed" in caplog.text


# -- the owner's files' word (HOME-SCAN-1, B-542) ---------------------------------

def test_a_change_of_the_owners_files_reaches_every_page_as_a_new_key(trail, monkeypatch):
    """library_counts' word that the owner's files changed — a scan queue's
    end, files removed — is said to every page by name as a key: another than
    the one its connect said, and the one a later connect says. Two words the
    page has not read yet are one; a word of another of the library's
    channels (a listen) says none, and nor does the canon's word on the
    files' channel that a track is now another — Home asks its shelves at a
    scan's end, never at every wake of the Library or a fold of tracklists."""
    import library_counts
    monkeypatch.setattr(library_counts, "_subscribers", [])
    monkeypatch.setattr(library_counts, "moved", lambda: None)
    library_counts.subscribe(settings_router._tell_owned, library_counts.OWNED_CHANGED,
                             library_counts.files_word)

    async def scenario():
        page = await Page().open()
        await page.named("guidance")
        await asyncio.to_thread(library_counts._heard, [Note("sautium_listens")])
        await asyncio.to_thread(library_counts._heard,
                                [Note("sautium_files_removed", "track 1a 2b"), Note("sautium_files_removed", "track 3c 4d")])
        await page.nothing_more()
        await asyncio.to_thread(library_counts._heard, [Note("sautium_scan_done")])
        await asyncio.to_thread(library_counts._heard,
                                [Note("sautium_files_removed", "track 1a 2b"), Note("sautium_files_removed")])
        said = await page.named("owned")
        assert set(said) == {"key"} and said["key"] != page.owned["key"]
        await page.nothing_more()
        later = await Page().open()
        assert later.owned == said
        for p in (page, later):
            await p.close()
    asyncio.run(scenario())


def test_no_screen_and_not_the_library_holds_a_stream_of_its_own():
    """The AI screen's three were connections a page held beside its two (the
    master's log of 2026-11-30: two tabs on the screen, eight connections,
    every other request held by the browser for nine minutes and refused as
    stale); the Library's was the second of those two (B-224: three tabs
    held six). A page's one stream is /api/events."""
    paths = {route.path for route in settings_router.router.routes}
    assert {p for p in paths if p.endswith("/stream")} == set()
    from routers import player as player_router
    assert "/api/events" in {route.path for route in player_router.events_router.routes}
