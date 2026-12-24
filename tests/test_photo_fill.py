"""PHOTO-FILL-1: a shown artist's photo arrives on the page that shows it.

The photo route (routers/covers.py) answers at once; the artists a page shows
with none it asks for by a signed request (want_photos), and they are left to
the one worker, which brings them — the
artist page's own photo first, then what was shown last — one at a time, a
picture of the owner's folders as fast as his disk gives it, one from
Wikimedia Commons at the pace, and says each photo that came to every page as
the Library's word `photos` (routers/settings.py), on the stream it already
has open. Nothing is polled and no request waits.

The rows and the pictures are fakes at the module's own seams here;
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
import commons  # noqa: E402


def ids(n: int) -> list:
    return [str(uuid.UUID(int=i + 1)) for i in range(n)]


def cover(artist_id: str) -> str:
    return uuid.UUID(artist_id).hex


class Node:
    """The artists' rows: `folder` a picture of the owner's still to be read,
    `commons` one Commons has, `wears` what each wears; `read` and `fetched`
    say what was brought, in order."""

    def __init__(self) -> None:
        self.folder, self.commons, self.wears, self.known = set(), set(), {}, set()
        self.read, self.fetched, self.words = [], [], []
        self.cooling = False
        self.on_fetch = lambda artist_id: None

    def add(self, *artist_ids, folder=False, commons=True) -> None:
        self.known.update(artist_ids)
        self.folder.update(artist_ids if folder else ())
        self.commons.update(artist_ids if commons else ())

    def choices(self, artist_id):
        wears = self.wears.get(artist_id)
        return ([] if artist_id in self.known else None, wears and SimpleNamespace(cover_id=wears),
                artist_id in self.folder)

    def wanting(self, artist_ids):
        return {i for i in artist_ids if i not in self.wears and i in self.folder | self.commons}

    def bring(self, artist_id):
        before = self.wears.get(artist_id)
        if artist_id in self.folder:
            self.folder.discard(artist_id)
            self.read.append(artist_id)
            self.wears[artist_id] = cover(artist_id)
        now = self.wears.get(artist_id)
        return before, now, ("mbid", artist_id) if now is None and artist_id in self.commons else None

    def fetch(self, artist_id, mbid, file):
        self.fetched.append(artist_id)
        self.on_fetch(artist_id)
        self.wears[artist_id] = cover(artist_id)
        return self.wears[artist_id]


@pytest.fixture
def node(monkeypatch):
    import routers.settings as settings_router
    node = Node()
    monkeypatch.setattr(covers_route, "_choices", node.choices)
    monkeypatch.setattr(covers_route, "_wanting", node.wanting)
    monkeypatch.setattr(covers_route, "_bring_sync", node.bring)
    monkeypatch.setattr(covers_route, "_fetch_sync", node.fetch)
    monkeypatch.setattr(covers_route, "_serve_cover_bytes",
                        lambda cover_id: covers_route.Response(content=cover_id.encode(), media_type="image/webp"))
    monkeypatch.setattr(covers_route, "_PHOTO_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(covers_route, "_photo_asks", covers_route._PhotoAsks())
    monkeypatch.setattr(covers_route, "_photo_worker", None)
    monkeypatch.setattr(covers_route, "_photos_stopped", False)
    monkeypatch.setattr(covers_route, "cooling_down", lambda source: node.cooling or None)
    monkeypatch.setattr(commons, "missed", lambda: None)
    monkeypatch.setattr(settings_router, "tell_photos", node.words.append)
    return node


def look(artist_id, shown="tile"):
    """What an <img> of his asks, and whoever is on the LAN may."""
    return covers_route.get_artist_photo(SimpleNamespace(headers={}), artist_id, shown=shown)


async def ask(artist_id, shown="tile"):
    """What a page does: the <img>, and his photo asked for where it has none."""
    answer = await look(artist_id, shown)
    if answer.status_code == 404:
        await covers_route.want_photos([(artist_id, shown == "page")])
    return answer


async def worked():
    """What the pages asked for is done."""
    while covers_route._photo_worker is not None and not covers_route._photo_worker.done():
        await covers_route._photo_worker


# ── the answer ───────────────────────────────────────────────────────────────

def test_every_tile_of_a_page_is_answered_at_once_while_the_first_is_fetched(node):
    """No request waits for a picture: the page's thirty are all answered
    while the first is under way — and all thirty come, each once, with no
    second showing."""
    page = ids(30)
    node.add(*page)
    fetching, go = threading.Event(), threading.Event()

    def held(_artist_id):
        fetching.set()
        assert go.wait(10)
    node.on_fetch = held

    async def run():
        first = await ask(page[0])
        await asyncio.to_thread(fetching.wait, 10)
        rest = [await ask(i) for i in page[1:]]
        assert not go.is_set() and node.fetched == page[:1]
        go.set()
        await worked()
        return [first, *rest], [await ask(i) for i in page]
    before, after = asyncio.run(run())
    assert {(r.status_code, r.headers["cache-control"]) for r in before} == {(404, "private, no-cache")}
    assert {(r.status_code, r.headers["cache-control"]) for r in after} == {(200, "private, no-cache")}
    assert node.fetched == page                                 # top of the page first
    assert node.words == [{i: cover(i)} for i in page]


def test_a_photo_worn_is_served_while_a_better_one_is_read(node):
    artist, = ids(1)
    node.add(artist, folder=True)
    node.wears[artist] = "one from Commons"

    async def run():
        first = await ask(artist)
        await worked()
        return first, await ask(artist)
    first, then = asyncio.run(run())
    assert (first.body, then.body) == (b"one from Commons", cover(artist).encode())
    assert node.read == [artist] and node.fetched == [] and node.words == [{artist: cover(artist)}]


def test_nothing_is_asked_for_where_there_is_nothing_to_bring(node):
    a, b = ids(2)
    node.add(a, b, commons=False)
    node.wears[a] = cover(a)

    async def run():
        return await ask(a), await ask(b), covers_route._photo_worker
    worn, none, worker = asyncio.run(run())
    assert (worn.status_code, none.status_code, worker) == (200, 404, None)
    with pytest.raises(covers_route.HTTPException):
        asyncio.run(ask(ids(3)[2]))


def test_an_img_alone_asks_wikimedia_for_nobody(node):
    """The photo route takes no signature: it has the owner's own picture read
    and names no artist to Commons — also where his own turns out to be no
    picture, and though a page asked for others."""
    a, b, c = ids(3)
    node.add(a, c)
    node.add(b, folder=True)

    def unreadable(artist_id):
        node.folder.discard(artist_id)
        node.read.append(artist_id)
        return None, None, ("mbid", artist_id)

    async def run():
        assert (await look(a, shown="page")).status_code == 404 and covers_route._photo_worker is None
        covers_route._bring_sync = unreadable
        await look(b)
        await worked()
        assert (node.read, node.fetched) == ([b], [])
        covers_route._bring_sync = node.bring
        await ask(c)
        await look(a)
        await worked()
    asyncio.run(run())
    assert node.fetched == [c]


# ── the order ────────────────────────────────────────────────────────────────

def test_the_artist_page_first_then_what_was_shown_last(node):
    """Two pages asked one after the other, a picture between them: the later
    page's tiles go before the rest of the earlier one's, each page in its
    own order, and an artist page's own photo before them all."""
    a, b = ids(6)[:3], ids(6)[3:]
    hero = ids(7)[6]
    node.add(*a, *b, hero)

    async def run():
        loop = asyncio.get_running_loop()
        shown, first_page, answered = asyncio.Event(), threading.Event(), threading.Event()

        def first_pick(_artist_id):
            assert first_page.wait(10)
            node.on_fetch = second_pick

        def second_pick(_artist_id):
            loop.call_soon_threadsafe(shown.set)
            assert answered.wait(10)
            node.on_fetch = lambda _i: None
        node.on_fetch = first_pick
        for i in a:
            await ask(i)
        first_page.set()
        await shown.wait()                  # a[0] is here, a[1] under way
        for i in b:
            await ask(i)
        await ask(hero, shown="page")
        answered.set()
        await worked()
    asyncio.run(run())
    assert node.fetched == [a[0], a[1], hero, *b, a[2]]


def test_an_artist_shown_again_moves_and_is_brought_once():
    asks = covers_route._PhotoAsks()
    a, b, c = ids(3)
    for i in (a, b, c):
        asks.ask(i, False)
    asks.ended()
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
    assert asks.take()[0] == a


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

def test_an_artist_asked_for_while_he_is_fetched_is_not_fetched_twice(node):
    artist, = ids(1)
    node.add(artist)
    fetching, go = threading.Event(), threading.Event()

    def held(_artist_id):
        fetching.set()
        assert go.wait(10)
    node.on_fetch = held

    async def run():
        await ask(artist)
        await asyncio.to_thread(fetching.wait, 10)
        for _ in range(3):
            await ask(artist)
        go.set()
        await worked()
    asyncio.run(run())
    assert node.fetched == [artist] and node.words == [{artist: cover(artist)}]


def test_the_cooldown_asks_for_nothing_and_the_owner_s_own_pictures_still_come(node):
    """A refusal arms the cooldown: nothing more is asked of Wikimedia, what
    was asked for goes, but a picture on the owner's disk is his. The showing
    after the cooldown asks."""
    page = ids(4)
    node.add(*page[:3])
    node.add(page[3], folder=True)

    def refused(artist_id):
        node.cooling = True
        raise RuntimeError("the source's refusal")
    node.on_fetch = refused

    async def run():
        for i in page:
            await ask(i)
        await worked()
        assert node.fetched == page[:1] and node.read == [page[3]] and not covers_route._photo_asks
        await ask(page[1])
        assert covers_route._photo_worker.done()
        node.cooling, node.on_fetch = False, lambda _i: None
        await ask(page[1])
        await worked()
    asyncio.run(run())
    assert node.fetched == [page[0], page[1]]
    assert node.words == [{page[3]: cover(page[3])}, {page[1]: cover(page[1])}]


def test_one_artist_s_failure_never_stops_the_rest(node):
    page = ids(3)
    node.add(*page)

    def fails(artist_id):
        if artist_id == page[0]:
            raise RuntimeError("boom")
    node.on_fetch = fails

    async def run():
        for i in page:
            await ask(i)
        await worked()
    asyncio.run(run())
    assert node.fetched == page and node.words == [{i: cover(i)} for i in page[1:]]


def test_what_is_asked_of_wikimedia_keeps_the_pace_and_the_disk_none(node, monkeypatch):
    page = ids(4)
    node.add(page[0], page[2])
    node.add(page[1], page[3], folder=True)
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
    node.on_fetch = took

    async def run():
        for i in page:
            await ask(i)
        await worked()
    asyncio.run(run())
    assert (node.fetched, node.read) == ([page[0], page[2]], [page[1], page[3]])
    assert starts == [100.0, 101.25] and slept == [1.0]


def test_a_stop_begins_no_fetch_and_waits_for_the_one_in_flight(node):
    page = ids(3)
    node.add(*page)
    fetching, go = threading.Event(), threading.Event()

    def held(_artist_id):
        fetching.set()
        assert go.wait(10)
    node.on_fetch = held

    async def run():
        for i in page:
            await ask(i)
        await asyncio.to_thread(fetching.wait, 10)
        stop = asyncio.create_task(covers_route.stop_photos())
        await asyncio.sleep(0)
        assert not stop.done()
        go.set()
        await stop
        assert node.wears == {page[0]: cover(page[0])}      # the one in flight ended, kept
        await ask(page[1])                                  # a request after the stop begins none
        assert covers_route._photo_worker.done()
    asyncio.run(run())
    assert node.fetched == page[:1]


def test_the_node_s_stop_ends_the_worker_beside_the_stops_that_wait():
    main = (REPO_ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    stop = main[main.index("    # Shutdown\n"):main.index("    close_pool()\n")]
    assert stop.index("waits.append(asyncio.create_task(stop_photos()))") < stop.index("await asyncio.gather(*waits)")


# ── an address owed, and MusicBrainz's answer ────────────────────────────────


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


def test_a_sleeve_s_word_never_takes_a_photo_s_place():
    import routers.settings as settings_router
    a, b = ids(2)

    async def run():
        stream = settings_router._LibraryStream(asyncio.get_running_loop())
        settings_router._library_streams.append(stream)
        try:
            settings_router.tell_photos({a: "1" * 32})
            settings_router.tell_photos({a: settings_router.SLEEVE, b: settings_router.SLEEVE})
            await stream.evt.wait()
            await asyncio.sleep(0)
            return settings_router.library_owed_words(stream)
        finally:
            settings_router._library_streams.remove(stream)
    assert asyncio.run(run()) == [("photos", {a: "1" * 32, b: "sleeve"})]
