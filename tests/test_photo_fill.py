"""PHOTO-FILL-1: a shown artist's photo arrives on the page that shows it.

The photo route (routers/covers.py) answers at once and leaves the artist it
has still to pick with one worker, which picks what the pages asked for — the
artist page's own photo first, then what was shown last — one at a time at
the source's pace, and says each photo that came to every page as the
Library's word `photos` (routers/settings.py), on the stream it already
holds. Until 2026-12-22 the request itself waited up to 2.5 s for its turn
and forgot it after: six of them held the browser's connections, and a page
of 30 tiles filled over five or six loads.

The picks' reads and writes are stood in for here (no database, no source);
tests/test_artist_photo_db.py runs the worker over the real ones."""

import asyncio
import json
import sys
import threading
import uuid
from types import SimpleNamespace

import pytest

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

covers_route = pytest.importorskip("routers.covers")
import artist_photo  # noqa: E402
import mb_answers  # noqa: E402

COMING, DAY, MINUTE = "no-store", "private, max-age=86400", "private, max-age=60"


def ids(n: int) -> list:
    return [str(uuid.UUID(int=i + 1)) for i in range(n)]


def md5(artist_id: str) -> str:
    return uuid.UUID(artist_id).hex


class Node:
    """The picks' rows, and Deezer behind them: `faces` whom it has a picture
    of, `picked` each pick made, in order; `asked` the MBID MusicBrainz is
    asked for as an artist is picked, `linked` the artists whose pick its
    answer contradicts, `empties` how many empty lists Deezer has for one."""

    def __init__(self) -> None:
        self.rows: dict = {}
        self.faces: set = set()
        self.picked: list = []
        self.words: list = []
        self.asked: dict = {}
        self.linked: dict = {}      # MBID -> the artists artist_photo.answered marks
        self.empties: dict = {}
        self.on_pick = lambda artist_id: None

    def add(self, *artist_ids, face=True, **row) -> None:
        for i in artist_ids:
            self.rows[i] = SimpleNamespace(**{"picture": None, "provider_artist_id": None,
                                              "picked": False, "moved": False,
                                              "none_lapsed": False, "unlinked": None, **row})
            if face:
                self.faces.add(i)

    def state(self, artist_id):
        row = self.rows.get(artist_id)
        return row and SimpleNamespace(**vars(row))

    def plan(self, artist_id, priority):
        return SimpleNamespace(asked=artist_id in self.asked,
                               decision=SimpleNamespace(mbid=self.asked.get(artist_id)))

    def pick(self, artist_id, plan, again):
        self.picked.append(artist_id)
        self.on_pick(artist_id)
        if self.empties.get(artist_id, 0) and not again:
            self.empties[artist_id] -= 1
            return artist_photo.Outcome.UNSURE
        row = self.rows[artist_id]
        row.picked, row.moved, row.none_lapsed = True, False, False
        if artist_id in self.faces:
            row.picture, row.provider_artist_id = md5(artist_id), 1
        return artist_photo.Outcome.SETTLED

    def answered(self, mbid):
        marked = self.linked.pop(mbid, [])
        for artist_id in marked:
            self.rows[artist_id].moved = True
        return marked

    def readdress(self, artist_id, provider_artist_id):
        self.picked.append(f"address of {artist_id}")
        if artist_id in self.faces:
            self.rows[artist_id].picture = md5(artist_id)
        else:
            self.rows[artist_id].moved = True


@pytest.fixture
def node(monkeypatch):
    import routers.settings as settings_router
    node = Node()
    monkeypatch.setattr(covers_route, "_photo_state", node.state)
    monkeypatch.setattr(covers_route, "_plan_sync", node.plan)
    monkeypatch.setattr(covers_route, "_pick_sync", node.pick)
    monkeypatch.setattr(covers_route, "_readdress_sync", node.readdress)
    monkeypatch.setattr(artist_photo, "answered", node.answered)
    monkeypatch.setattr(covers_route, "_PHOTO_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(covers_route, "_photo_asks", covers_route._PhotoAsks())
    monkeypatch.setattr(covers_route, "_photo_worker", None)
    monkeypatch.setattr(covers_route, "_photo_loop", None)
    node.cooling = False
    monkeypatch.setattr(covers_route, "cooling_down", lambda source: node.cooling)
    monkeypatch.setattr(settings_router, "tell_photos", node.words.append)
    return node


def ask(artist_id, shown="tile"):
    return covers_route.get_artist_photo(artist_id, shown=shown)


async def worked():
    """What the pages asked for is done."""
    while covers_route._photo_worker is not None and not covers_route._photo_worker.done():
        await covers_route._photo_worker


# ── the answer ───────────────────────────────────────────────────────────────

def test_every_tile_of_a_page_is_answered_at_once_while_the_first_is_picked(node):
    """No request waits for the source: the page's thirty are all answered
    while the first pick is under way, each "not yet", which no browser keeps
    — and all thirty come, each picked once, with no second showing."""
    page = ids(30)
    node.add(*page)
    picking, go = threading.Event(), threading.Event()

    def held(_artist_id):
        picking.set()
        assert go.wait(10)
    node.on_pick = held

    async def run():
        first = await ask(page[0])
        await asyncio.to_thread(picking.wait, 10)
        rest = [await ask(i) for i in page[1:]]
        assert not go.is_set() and node.picked == page[:1]
        go.set()
        await worked()
        return [first, *rest], [await ask(i) for i in page]
    before, after = asyncio.run(run())
    assert {(r.status_code, r.headers["cache-control"]) for r in before} == {(404, COMING)}
    assert {(r.status_code, r.headers["cache-control"]) for r in after} == {(302, DAY)}
    assert node.picked == page                                  # top of the page first
    assert node.words == [{i: md5(i)} for i in page]


def test_a_photo_worn_is_served_while_its_marked_pick_is_picked_again(node):
    artist, = ids(1)
    node.add(artist, picked=True, moved=True, picture="0" * 32, provider_artist_id=7)

    async def run():
        first = await ask(artist)
        await worked()
        return first, await ask(artist)
    first, then = asyncio.run(run())
    assert (first.status_code, first.headers["cache-control"]) == (302, MINUTE)
    assert "0" * 32 in first.headers["location"] and md5(artist) in then.headers["location"]
    assert node.words == [{artist: md5(artist)}]


def test_nothing_is_asked_for_a_settled_photo_or_a_settled_none(node):
    wears, none = ids(2)
    node.add(wears, picked=True, picture=md5(wears), provider_artist_id=1)
    node.add(none, picked=True)

    async def run():
        out = await ask(wears), await ask(none)
        assert covers_route._photo_worker is None
        return out
    a, b = asyncio.run(run())
    assert (a.status_code, a.headers["cache-control"]) == (302, DAY)
    assert (b.status_code, b.headers["cache-control"]) == (404, "public, max-age=300")


# ── the order ────────────────────────────────────────────────────────────────

def test_the_artist_page_first_then_what_was_shown_last(node):
    """Two pages asked one after the other, a pick between them: the later
    page's tiles go before the rest of the earlier one's, each page in its
    own order, and an artist page's own photo before them all."""
    a, b = ids(6)[:3], ids(6)[3:]
    hero = ids(7)[6]
    node.add(*a, *b, hero)

    async def run():
        for i in a:
            await ask(i)
        shown = asyncio.Event()
        loop = asyncio.get_running_loop()
        answered = threading.Event()

        def first_pick(_artist_id):
            node.on_pick = second_pick

        def second_pick(_artist_id):
            loop.call_soon_threadsafe(shown.set)
            assert answered.wait(10)
            node.on_pick = lambda _i: None
        node.on_pick = first_pick
        await shown.wait()                  # a[0] is picked, a[1] under way
        for i in b:
            await ask(i)
        await ask(hero, shown="page")
        answered.set()
        await worked()
    asyncio.run(run())
    assert node.picked == [a[0], a[1], hero, *b, a[2]]


def test_an_artist_shown_again_moves_and_is_picked_once():
    asks = covers_route._PhotoAsks()
    a, b, c = ids(3)
    for i in (a, b, c):
        asks.ask(i, False)
    asks.pick_ended()
    asks.ask(b, False)
    assert len(asks) == 3
    assert [asks.take()[0] for _ in range(3)] == [b, a, c]


def test_a_page_that_asks_twice_at_once_keeps_its_order():
    """Its stream connects as its tiles are answered, and it asks again for
    those already found missing: the tiles above are not put behind the rest."""
    asks = covers_route._PhotoAsks()
    page = ids(5)
    for i in page:
        asks.ask(i, False)
    for i in page[:3]:
        asks.ask(i, False)
    assert [asks.take()[0] for _ in range(5)] == page


def test_an_artist_whose_page_was_opened_stays_first_when_his_tile_is_shown():
    asks = covers_route._PhotoAsks()
    a, b = ids(2)
    asks.ask(a, True)
    asks.ask(b, False)
    asks.ask(a, False)
    artist_id, ask_ = asks.take()
    assert artist_id == a and ask_.page


def test_past_the_bound_the_tile_asked_longest_ago_falls_out(monkeypatch):
    """... and is asked again at its next showing; the artist page's own
    photo stays, however long ago it was asked."""
    monkeypatch.setattr(covers_route, "_PHOTO_ASKS_MAX", 3)
    asks = covers_route._PhotoAsks()
    hero, a, b, c, d = ids(5)
    asks.ask(hero, True)
    for i in (a, b, c, d):
        asks.ask(i, False)
    assert len(asks) == 3
    assert [asks.take()[0] for _ in range(3)] == [hero, c, d]


# ── the worker ───────────────────────────────────────────────────────────────

def test_an_artist_asked_for_while_he_is_picked_is_not_picked_twice(node):
    artist, = ids(1)
    node.add(artist)
    picking, go = threading.Event(), threading.Event()

    def held(_artist_id):
        picking.set()
        assert go.wait(10)
    node.on_pick = held

    async def run():
        await ask(artist)
        await asyncio.to_thread(picking.wait, 10)
        for _ in range(3):
            await ask(artist)
        go.set()
        await worked()
    asyncio.run(run())
    assert node.picked == [artist] and node.words == [{artist: md5(artist)}]


def test_a_miss_says_nothing_and_is_not_asked_for_again(node):
    artist, = ids(1)
    node.add(artist, face=False)

    async def run():
        await ask(artist)
        await worked()
        return await ask(artist)
    resp = asyncio.run(run())
    assert (resp.status_code, resp.headers["cache-control"]) == (404, "public, max-age=300")
    assert node.picked == [artist] and node.words == []


def test_a_face_the_pick_withdraws_is_said_too(node, monkeypatch):
    """A row of namesakes wore a face the evidence no longer names (B-507):
    the page that shows it is told, as it is of a photo that came."""
    artist, = ids(1)
    node.add(artist, face=False, picked=True, moved=True, picture=md5(artist), provider_artist_id=1)

    def pick(artist_id, plan, again):
        outcome = node.pick(artist_id, plan, again)
        node.rows[artist_id].picture = node.rows[artist_id].provider_artist_id = None
        return outcome
    monkeypatch.setattr(covers_route, "_pick_sync", pick)

    async def run():
        await ask(artist)
        await worked()
        return await ask(artist)
    resp = asyncio.run(run())
    assert (resp.status_code, resp.headers["cache-control"]) == (404, "public, max-age=300")
    assert node.words == [{artist: None}]


def test_a_photo_picked_again_the_same_says_nothing(node):
    artist, = ids(1)
    node.add(artist, picked=True, moved=True, picture=md5(artist), provider_artist_id=1)

    async def run():
        await ask(artist)
        await worked()
    asyncio.run(run())
    assert node.picked == [artist] and node.words == []


def test_the_cooldown_lets_what_is_left_go(node):
    """A refusal of the source arms its cooldown during a pick: nothing more
    is asked of it, what was asked for goes, and a request meanwhile is
    answered for a minute and asks for nothing. The showing after asks."""
    page = ids(4)
    node.add(*page)

    def refused(artist_id):
        node.cooling = True
        raise RuntimeError("the source's refusal")
    node.on_pick = refused

    async def run():
        for i in page:
            await ask(i)
        await worked()
        assert node.picked == page[:1] and not covers_route._photo_asks
        meanwhile = await ask(page[1])
        assert covers_route._photo_worker.done()
        node.cooling, node.on_pick = False, lambda _i: None
        await ask(page[1])
        await worked()
        return meanwhile
    resp = asyncio.run(run())
    assert (resp.status_code, resp.headers["cache-control"]) == (404, "public, max-age=60")
    assert node.picked == [page[0], page[1]] and node.words == [{page[1]: md5(page[1])}]


def test_one_pick_s_failure_never_stops_the_rest(node):
    page = ids(3)
    node.add(*page)

    def fails(artist_id):
        if artist_id == page[0]:
            raise RuntimeError("boom")
    node.on_pick = fails

    async def run():
        for i in page:
            await ask(i)
        await worked()
    asyncio.run(run())
    assert node.picked == page and node.words == [{i: md5(i)} for i in page[1:]]


def test_the_picks_keep_the_pace(node, monkeypatch):
    """The source is asked no sooner than the interval after the last pick's
    end; an artist who needs nothing of it takes no pace."""
    page = ids(3)
    node.add(*page)
    monkeypatch.setattr(covers_route, "_PHOTO_MIN_INTERVAL", 1.0)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(covers_route, "_photo_last_call", 0.0)
    monkeypatch.setattr(covers_route, "time", SimpleNamespace(monotonic=lambda: clock.now))
    slept, starts = [], []
    real_sleep = asyncio.sleep

    async def sleep(seconds, *a):
        slept.append(round(seconds, 3))
        clock.now += seconds
        await real_sleep(0)
    monkeypatch.setattr(covers_route.asyncio, "sleep", sleep)

    def took(_artist_id):
        starts.append(clock.now)
        clock.now += 0.25
    node.on_pick = took

    async def run():
        for i in page:
            await ask(i)
        # settled by another page's ask before its turn: it asks nothing
        node.rows[page[1]].picked = True
        await worked()
    asyncio.run(run())
    assert node.picked == [page[0], page[2]]
    assert starts == [100.0, 101.25] and slept == [1.0]


def test_a_stop_begins_no_pick_and_waits_for_the_one_in_flight(node):
    page = ids(3)
    mbid = str(uuid.UUID(int=77))
    node.add(*page)
    picking, go = threading.Event(), threading.Event()

    def held(_artist_id):
        picking.set()
        assert go.wait(10)
    node.on_pick = held

    async def run():
        for i in page:
            await ask(i)
        await asyncio.to_thread(picking.wait, 10)
        covers_route._photo_asks.linking(page[2], mbid)
        node.linked[mbid] = [page[2]]
        stop = asyncio.create_task(covers_route.stop_photos())
        await asyncio.sleep(0)
        assert not stop.done()
        go.set()
        await stop
        assert node.rows[page[0]].picked        # the pick in flight ended, kept
        covers_route._on_mb_item_end("artist", mbid)
        await asyncio.sleep(0)
        assert covers_route._photo_worker.done()
    asyncio.run(run())
    assert node.picked == page[:1]


def test_the_node_s_stop_ends_the_worker_beside_the_stops_that_wait():
    main = (REPO_ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    stop = main[main.index("    # Shutdown\n"):main.index("    close_pool()\n")]
    assert stop.index("waits.append(asyncio.create_task(stop_photos()))") < stop.index("await asyncio.gather(*waits)")


# ── an address owed, and MusicBrainz's answer ────────────────────────────────

def test_an_address_owed_is_asked_alone_and_a_picture_gone_has_him_picked_whole(node):
    kept, gone = ids(2)
    node.add(kept, gone, picked=True, provider_artist_id=9)
    node.faces.discard(gone)

    def found(artist_id):
        node.faces.add(artist_id)           # the search finds another page of his
    node.on_pick = found

    async def run():
        first = await ask(kept)
        await ask(gone)
        await worked()
        return first
    assert asyncio.run(run()).headers["cache-control"] == COMING
    assert node.picked == [f"address of {kept}", f"address of {gone}", gone]
    assert node.words == [{kept: md5(kept)}, {gone: md5(gone)}]


def test_no_pick_waits_for_musicbrainz_and_its_answer_has_a_contradicted_one_made_again(node):
    """Both are picked at their showing. The answer about the one's MBID
    marks his pick, and he is picked again with no other showing; the
    other's agrees, and nothing is asked. An item of another kind, or of an
    MBID nobody is picked for, does nothing."""
    contradicted, agrees = ids(2)
    m, n = str(uuid.UUID(int=77)), str(uuid.UUID(int=78))
    node.add(contradicted, agrees)
    node.asked = {contradicted: m, agrees: n}

    async def run():
        await ask(contradicted)
        await ask(agrees)
        await worked()
        assert node.picked == [contradicted, agrees]
        node.linked[m] = [contradicted]
        node.asked.clear()                  # what is kept is asked no more
        for kind, mbid in (("release", m), ("artist", str(uuid.UUID(int=79))), ("artist", n)):
            await asyncio.to_thread(covers_route._on_mb_item_end, kind, mbid)
        await asyncio.sleep(0)
        await worked()
        assert node.picked == [contradicted, agrees]
        await asyncio.to_thread(covers_route._on_mb_item_end, "artist", m)
        await asyncio.sleep(0)
        await worked()
    asyncio.run(run())
    assert node.picked == [contradicted, agrees, contradicted]
    assert not covers_route._photo_asks._linking


def test_an_answer_that_comes_while_he_is_picked_is_not_missed(node):
    """Its word finds no pick to mark; the pick's own end compares again."""
    artist, = ids(1)
    mbid = str(uuid.UUID(int=77))
    node.add(artist)
    node.asked[artist] = mbid

    def answered_now(_artist_id):
        node.on_pick = lambda _i: None
        covers_route._on_mb_item_end("artist", mbid)    # marks nothing: no pick is stored yet
        node.linked[mbid] = [artist]
    node.on_pick = answered_now

    async def run():
        await ask(artist)
        await worked()
    asyncio.run(run())
    assert node.picked == [artist, artist] and not node.rows[artist].moved


def test_a_marked_pick_that_fails_is_left_to_the_next_showing(node, monkeypatch):
    """Deezer refuses or stalls: the row stays marked, and the worker does not
    ask for it again and again."""
    artist, = ids(1)
    node.add(artist, picked=True, moved=True, picture="0" * 32, provider_artist_id=7)

    def fails(artist_id, plan, again):
        node.picked.append(artist_id)
        return artist_photo.Outcome.FAILED
    monkeypatch.setattr(covers_route, "_pick_sync", fails)

    async def run():
        await ask(artist)
        await asyncio.wait_for(worked(), 10)
    asyncio.run(run())
    assert node.picked == [artist]


# ── an empty list ────────────────────────────────────────────────────────────

def test_one_answered_with_an_empty_list_is_asked_once_more_behind_the_rest(node):
    """Whoever opened his page: right behind the first, the second would meet
    the same hiccup. The second is believed."""
    page = ids(4)
    node.add(*page)
    node.add(page[1], face=False)
    node.faces.discard(page[1])
    node.empties = {page[0]: 1, page[1]: 5}

    async def run():
        await ask(page[0], shown="page")
        for i in page[1:]:
            await ask(i)
        await worked()
        return [await ask(i) for i in page]
    after = asyncio.run(run())
    assert node.picked == [*page, page[0], page[1]]
    assert [r.headers["cache-control"] for r in after] == [DAY, "public, max-age=300", DAY, DAY]
    assert not covers_route._photo_asks._empties


def test_an_empty_list_of_long_ago_puts_an_opened_page_behind_nothing(monkeypatch):
    """Within the minute he keeps his place behind the rest, shown again or
    opened; after it his page goes first, as any does — and a second empty
    list is believed still."""
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(covers_route, "time", SimpleNamespace(monotonic=lambda: clock.now))
    asks = covers_route._PhotoAsks()
    hero, a, b = ids(3)
    asks.ask(hero, False)
    asks.ask(a, False)
    asks.empty(*asks.take())
    asks.ask(hero, True)
    asks.ask(b, False)
    assert [asks.take()[0] for _ in range(3)] == [a, b, hero]
    clock.now += covers_route._EMPTY_APART
    asks.ask(a, False)
    asks.ask(hero, True)
    assert [asks.take()[0] for _ in range(2)] == [hero, a] and asks.had_empty(hero)


def test_an_empty_list_with_nothing_else_asked_for_is_left_to_a_showing_a_minute_on(node, monkeypatch):
    """... though a page showed him again while he was picked."""
    artist, = ids(1)
    node.add(artist)
    node.empties[artist] = 1
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(covers_route, "_photo_last_call", 0.0)
    monkeypatch.setattr(covers_route, "time", SimpleNamespace(monotonic=lambda: clock.now))
    picking, go = threading.Event(), threading.Event()

    def held(_artist_id):
        picking.set()
        assert go.wait(10)
    node.on_pick = held

    async def run():
        await ask(artist)
        await asyncio.to_thread(picking.wait, 10)
        await ask(artist)
        go.set()
        await worked()
        assert node.picked == [artist]
        soon = await ask(artist)
        assert covers_route._photo_worker.done()
        clock.now += covers_route._EMPTY_APART
        later = await ask(artist)
        await worked()
        return soon, later
    soon, later = asyncio.run(run())
    assert (soon.status_code, soon.headers["cache-control"]) == (404, "public, max-age=60")
    assert later.headers["cache-control"] == COMING
    assert node.picked == [artist, artist] and node.words == [{artist: md5(artist)}]


def test_the_artist_page_asks_musicbrainz_at_the_person_s_priority(node, monkeypatch):
    tile, page = ids(2)
    node.add(tile, page)
    asked = {}

    def plan(artist_id, priority):
        asked[artist_id] = priority
        return node.plan(artist_id, priority)
    monkeypatch.setattr(covers_route, "_plan_sync", plan)

    async def run():
        await ask(tile)
        await ask(page, shown="page")
        await worked()
    asyncio.run(run())
    assert asked == {tile: mb_answers.PRIORITY_DISCOVERY, page: mb_answers.PRIORITY_PERSON}


# ── the word ─────────────────────────────────────────────────────────────────

def test_the_photos_come_as_one_word_on_the_page_s_stream():
    """What settled since the connection's last word goes together, whole
    once, and nothing is said of photos at a connect."""
    import routers.settings as settings_router
    a, b = ids(2)

    async def run():
        stream = settings_router._LibraryStream(asyncio.get_running_loop())
        settings_router._library_streams.append(stream)
        try:
            settings_router.tell_photos({a: "1" * 32})
            settings_router.tell_photos({b: "2" * 32})
            await stream.evt.wait()
            await asyncio.sleep(0)
            said = settings_router.library_owed_words(stream)
            settings_router.tell_photos({a: "3" * 32})
            await stream.evt.wait()
            return said, settings_router.library_owed_words(stream)
        finally:
            settings_router._library_streams.remove(stream)
    first, then = asyncio.run(run())
    assert first == [("photos", {a: "1" * 32, b: "2" * 32})]
    assert then == [("photos", {a: "3" * 32})]
    json.dumps(first)                       # as the stream sends it
