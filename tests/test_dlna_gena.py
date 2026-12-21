"""The GENA callback server (dlna_backend._ensure_notify): an event whose
subscription is not known is kept only while a SUBSCRIBE of the node's is in
flight or just answered, so many and so long, and played to its subscription
when the answer names it; any other is refused. Its body is bounded. An event
older than one of its subscription already taken is answered and not taken,
and its service read again by the reader its backend gave (read_late)."""

import asyncio
import socket
import sys
from pathlib import Path

import pytest
from aiohttp import ClientSession

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from config import settings  # noqa: E402
from playback import dlna_backend  # noqa: E402

pytestmark = pytest.mark.skipif(not dlna_backend.HAS_UPNP, reason="async-upnp-client not installed")

EVENT = ('<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0"><e:property>'
         '<LastChange>x</LastChange></e:property></e:propertyset>')


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def notify(monkeypatch):
    """The process's notify server, on a free port of its own, gone after."""
    monkeypatch.setattr(settings, "dlna_gena_port", _free_port())
    monkeypatch.setattr(settings, "media_proxy_advertised_host", "127.0.0.1")
    monkeypatch.setattr(dlna_backend, "_shared_notify", None)
    monkeypatch.setattr(dlna_backend, "_shared_notify_host", None)
    return settings.dlna_gena_port


def _event(seq: int) -> str:
    """An event that names its own SEQ, so what a subscription was told says which it took."""
    return EVENT.replace(">x<", f">e{seq}<")


async def _post(port: int, sid: str, body: str = EVENT, seq: int = 0) -> int:
    async with ClientSession() as session:
        async with session.request("NOTIFY", f"http://127.0.0.1:{port}/notify", data=body, headers={
                "NT": "upnp:event", "NTS": "upnp:propchange", "SID": sid, "SEQ": str(seq),
                "Content-Type": 'text/xml; charset="utf-8"'}) as r:
            return r.status


def _kept(handler) -> int:
    return len(getattr(handler, "_backlog", {})) + len(getattr(handler, "_early", {}))


def test_an_event_no_subscription_expects_is_refused_and_not_kept(notify):
    async def scenario():
        server = await dlna_backend._ensure_notify(dlna_backend._BoundedRequester(timeout=10), None)
        try:
            statuses = [await _post(notify, f"uuid:nobody-{i}") for i in range(40)]
            return statuses, _kept(server.event_handler)
        finally:
            await server.async_stop_server()
    statuses, kept = asyncio.run(scenario())
    assert set(statuses) == {412} and kept == 0


class _Service:
    """What a subscription is to the handler: an event URL, and the state
    variables it is told."""
    event_sub_url = "http://127.0.0.1:9/event"

    def __init__(self):
        self.changes = []

    def notify_changed_state_variables(self, changes):
        self.changes.append(changes)


def _subscribe_meeting(notify, strangers: int, wait: float = 0.0):
    """A SUBSCRIBE whose renderer sends its first event before it answers —
    and `strangers` events of other SIDs beside it — then, `wait` seconds
    later, answers with its SID: (the SID, what the subscription was told,
    the statuses, what is kept)."""
    from async_upnp_client.const import HttpResponse

    async def scenario():
        early_sid = "uuid:the-renderer-1"
        server = await dlna_backend._ensure_notify(dlna_backend._BoundedRequester(timeout=10), None)
        handler = server.event_handler

        class Renderer:
            async def async_http_request(self, request):
                statuses = [await _post(notify, early_sid)]
                statuses += [await _post(notify, f"uuid:stranger-{i}") for i in range(strangers)]
                Renderer.statuses = statuses
                await asyncio.sleep(wait)
                return HttpResponse(200, {"sid": early_sid, "timeout": "Second-1800"}, "")
        handler._requester = Renderer()
        service = _Service()
        try:
            sid, _ = await handler.async_subscribe(service)
            return sid, service.changes, Renderer.statuses, _kept(handler)
        finally:
            handler._requester = dlna_backend._BoundedRequester(timeout=10)
            await server.async_stop_server()
            dlna_backend._shared_notify = None
    return asyncio.run(scenario())


def test_an_early_event_reaches_its_subscription_and_the_early_ones_are_bounded(notify):
    sid, changes, statuses, kept = _subscribe_meeting(notify, strangers=5)
    assert sid == "uuid:the-renderer-1"
    assert changes == [{"LastChange": "x"}]
    assert set(statuses) == {200} and kept == 5
    _, _, statuses, kept = _subscribe_meeting(notify, strangers=3 * dlna_backend._EARLY_EVENTS)
    assert set(statuses) == {200} and kept == dlna_backend._EARLY_EVENTS


def test_a_notify_body_is_bounded(notify):
    async def scenario():
        server = await dlna_backend._ensure_notify(dlna_backend._BoundedRequester(timeout=10), None)
        try:
            return await _post(notify, "uuid:nobody", "x" * (dlna_backend._NOTIFY_BODY_MAX + 1))
        finally:
            await server.async_stop_server()
    assert asyncio.run(scenario()) == 413


def test_an_early_event_older_than_its_window_is_not_played(notify, monkeypatch):
    monkeypatch.setattr(dlna_backend, "_EARLY_EVENT_SECONDS", 0.2)
    sid, changes, statuses, _kept_now = _subscribe_meeting(notify, strangers=0, wait=0.4)
    assert sid == "uuid:the-renderer-1" and statuses == [200] and changes == []


def test_an_event_without_a_sid_is_refused_and_kept_nowhere(notify):
    async def scenario():
        server = await dlna_backend._ensure_notify(dlna_backend._BoundedRequester(timeout=10), None)
        try:
            return await _post(notify, ""), _kept(server.event_handler)
        finally:
            await server.async_stop_server()
    assert asyncio.run(scenario()) == (412, 0)


class _Reader:
    """A backend's reader of a service a late event of was left."""

    def __init__(self):
        self.reads = []

    async def read(self, service):
        self.reads.append(service)


async def _reads_ended(handler) -> None:
    """Every read again under way ended, and those owed after them."""
    while handler._reading:
        # A read's end callback, begun before the gather's, begins the one owed
        await asyncio.gather(*handler._reading.values())


def _taken(notify, seqs) -> tuple[list, list, int]:
    """The events numbered `seqs`, in that order, to a subscription the
    handler knows: (the statuses, the SEQs it was told, how many times its
    service was read again)."""
    async def scenario():
        server = await dlna_backend._ensure_notify(dlna_backend._BoundedRequester(timeout=10), None)
        handler, service, reader = server.event_handler, _Service(), _Reader()
        handler._subscriptions["uuid:the-renderer-1"] = service
        handler.read_late(service, reader.read)
        try:
            statuses = [await _post(notify, "uuid:the-renderer-1", _event(n), n) for n in seqs]
            await _reads_ended(handler)
            assert set(map(id, reader.reads)) <= {id(service)}
            return statuses, [int(c["LastChange"][1:]) for c in service.changes], len(reader.reads)
        finally:
            await server.async_stop_server()
            dlna_backend._shared_notify = None
    return asyncio.run(scenario())


@pytest.mark.parametrize("seqs, taken", [
    # B-526: the load's STOPPED (1) landing after its Play's PLAYING (2)
    ([0, 2, 1, 3], [0, 2, 3]),
    # the initial event's snapshot (0) landing after the first change
    ([1, 0], [1]),
    # SEQ wraps from 4294967295 to 1: past the wrap is newer, before it older
    ([4294967294, 4294967295, 1, 4294967295, 4294967294, 2], [4294967294, 4294967295, 1, 2]),
    # a renderer that numbers nothing: the same number again is taken as it comes
    ([0, 0, 0], [0, 0, 0]),
    # numbering afresh: further back than _LATE_EVENTS is a new count, not a late event
    ([40, 41, 0, 1, 41 - dlna_backend._LATE_EVENTS], [40, 41, 0, 1, 41 - dlna_backend._LATE_EVENTS]),
    ([40, 41, 41 - dlna_backend._LATE_EVENTS, 30], [40, 41]),
])
def test_an_event_older_than_one_taken_is_answered_and_not_taken(notify, seqs, taken):
    statuses, told, reads = _taken(notify, seqs)
    assert set(statuses) == {200} and told == taken
    assert reads == len(seqs) - len(taken)              # each event left, its service read again


def test_an_early_event_older_than_another_early_one_is_not_played(notify):
    """Before the SUBSCRIBE's answer, its renderer's events land out of
    order — the initial event's snapshot after the first change: the newer
    is played to the subscription, the older one not, and once the answer
    names the subscription its service is read again."""
    from async_upnp_client.const import HttpResponse

    async def scenario():
        sid = "uuid:the-renderer-1"
        server = await dlna_backend._ensure_notify(dlna_backend._BoundedRequester(timeout=10), None)
        handler = server.event_handler

        class Renderer:
            async def async_http_request(self, request):
                Renderer.statuses = [await _post(notify, sid, _event(1), 1), await _post(notify, sid, _event(0), 0)]
                return HttpResponse(200, {"sid": sid, "timeout": "Second-1800"}, "")
        handler._requester = Renderer()
        service, reader = _Service(), _Reader()
        handler.read_late(service, reader.read)
        try:
            await handler.async_subscribe(service)
            await _reads_ended(handler)
            read = list(reader.reads)
            later = await _post(notify, sid, _event(0), 0)
            await _reads_ended(handler)
            return (Renderer.statuses + [later], [int(c["LastChange"][1:]) for c in service.changes],
                    [r is service for r in read], len(reader.reads))
        finally:
            handler._requester = dlna_backend._BoundedRequester(timeout=10)
            await server.async_stop_server()
            dlna_backend._shared_notify = None
    statuses, told, read, reads = asyncio.run(scenario())
    assert set(statuses) == {200} and told == [1]
    assert read == [True] and reads == 2                 # at the answer, and for the later one again


def test_events_left_while_their_service_is_read_again_are_owed_one_read_more(notify):
    """One read of a service at a time — two in flight would set their
    answers in either order — and late events left during it owe one more
    read, begun when it ends."""
    async def scenario():
        server = await dlna_backend._ensure_notify(dlna_backend._BoundedRequester(timeout=10), None)
        handler, service, reads, release = server.event_handler, _Service(), [], asyncio.Event()

        class Slow:
            async def read(self, svc):
                reads.append(svc)
                if len(reads) == 1:
                    await release.wait()
        reader = Slow()
        handler._subscriptions["uuid:the-renderer-1"] = service
        handler.read_late(service, reader.read)
        try:
            statuses = [await _post(notify, "uuid:the-renderer-1", _event(n), n) for n in (5, 1, 2, 3)]
            during = len(reads)
            release.set()
            await _reads_ended(handler)
            return statuses, during, len(reads)
        finally:
            await server.async_stop_server()
            dlna_backend._shared_notify = None
    statuses, during, reads = asyncio.run(scenario())
    assert set(statuses) == {200} and (during, reads) == (1, 2)
