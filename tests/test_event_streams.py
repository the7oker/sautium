"""The backend's event streams end as its server's stop begins
(backend/serving.py, EventStream and Server.shutdown).

The Web UI's streams never end by themselves. uvicorn waited out its whole
graceful window on them before the lifespan's shutdown, then cancelled them
— a traceback for each open tab in backend.log, and five of the ten seconds
the launcher gives a stop (2026-10-25). Here a real serving.Server serves an
app shaped as the backend's — a BaseHTTPMiddleware in front, as its
no_cache_static is — and its streams wait as the backend's do, on an event with a
keepalive timeout. The grace is long, so a stop that waited on a stream
would show; the stop must not.

And a stream a device token opened ends once Sign out › "All other devices"
ends that token (B-442): behind the real signing middleware, the sign-out
made from another thread as the grant lane makes it; one under the token of
now, or the host's own key, stays.
"""

import asyncio
import hashlib
import logging
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware

import serving

GRACE_S = 30


class Passing(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        return await call_next(request)


def _app(state: dict) -> FastAPI:
    app = FastAPI()
    app.add_middleware(Passing)

    def stream(name: str):
        async def gen():
            evt = asyncio.Event()
            try:
                yield "data: {}\n\n"
                while True:
                    try:
                        await asyncio.wait_for(evt.wait(), timeout=20.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                state.setdefault("closed", []).append(name)
        return serving.EventStream(gen())

    @app.get("/events")
    async def events():
        return stream("events")

    @app.get("/flood")
    async def flood():
        async def gen():
            try:
                while True:
                    yield "data: " + "x" * 65536 + "\n\n"
            finally:
                state.setdefault("closed", []).append("flood")
        # Held, so no collection of it closes it in the stream's place
        state["flood"] = gen()
        return serving.EventStream(state["flood"])

    @app.get("/late")
    async def late():
        # Still on its way to the stream when the stop begins
        state["late_asked"].set()
        await state["late_go"].wait()
        return stream("late")

    return app


async def _open(port: int, path: str, headers: dict = None):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    more = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    writer.write(f"GET {path} HTTP/1.1\r\nHost: test\r\n{more}\r\n".encode())
    await writer.drain()
    return reader, writer


async def _rest(reader) -> bytes:
    """What the stream sends until it ends — in far less than the grace."""
    return await asyncio.wait_for(reader.read(), timeout=5)


async def _until(cond, within: float = 5) -> None:
    deadline = time.monotonic() + within
    while not cond():
        assert time.monotonic() < deadline, "it never came"
        await asyncio.sleep(0.01)


@pytest.fixture
def served():
    """A serving.Server on a loopback port: (run, state). `run(scenario)`
    starts it, runs `scenario(port, server)` and returns what the scenario
    returns with the seconds the stop took."""
    state: dict = {}

    def run(scenario, app=_app):
        async def main():
            state["late_asked"], state["late_go"] = asyncio.Event(), asyncio.Event()
            server = serving.Server(uvicorn.Config(
                app(state), host="127.0.0.1", port=0, log_config=None, lifespan="off",
                timeout_graceful_shutdown=GRACE_S))
            serve = asyncio.create_task(server.serve())
            await _until(lambda: server.started)
            port = server.servers[0].sockets[0].getsockname()[1]
            outcome = await scenario(port, server)
            await serve
            return outcome
        return asyncio.run(main())
    return run, state


def test_an_open_stream_ends_complete_as_the_stop_begins(served, caplog):
    run, state = served

    async def scenario(port, server):
        streams = [await _open(port, "/events") for _ in range(2)]
        for reader, _ in streams:
            head = await reader.readuntil(b"data: {}\n\n")
            assert head.startswith(b"HTTP/1.1 200")
        began = time.monotonic()
        server.should_exit = True
        rests = [await _rest(reader) for reader, _ in streams]
        for _, writer in streams:
            writer.close()
        return began, rests

    with caplog.at_level(logging.INFO):
        began, rests = run(scenario)
    took = time.monotonic() - began
    # Each a completed chunked response, ended in order, its generator closed
    assert [rest.endswith(b"0\r\n\r\n") for rest in rests] == [True, True]
    assert state["closed"] == ["events", "events"]
    assert took < 2, took
    said = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert said == [], said


def test_a_stop_that_meets_a_stream_mid_send_closes_its_generator(served):
    """A generator that never waits but in its yield: every cancel lands in
    the stream's send, the generator left at its yield. The stream's end
    closes it — its cleanup runs before the response ends, not whenever,
    if ever, the generator is collected."""
    run, state = served

    async def scenario(port, server):
        reader, writer = await _open(port, "/flood")
        await reader.readuntil(b"data: ")
        server.should_exit = True
        await _until(lambda: "flood" in state.get("closed", []))
        rest = await _rest(reader)
        writer.close()
        return rest

    assert run(scenario).endswith(b"0\r\n\r\n")


def test_a_stream_that_starts_once_the_stop_began_ends_at_once(served, caplog):
    run, state = served

    async def scenario(port, server):
        loop = asyncio.get_running_loop()
        reader, writer = await _open(port, "/late")
        await state["late_asked"].wait()
        began = time.monotonic()
        server.should_exit = True
        await _until(lambda: loop in serving._stopping)    # the stop began on this loop
        state["late_go"].set()
        rest = await _rest(reader)
        writer.close()
        return began, rest

    with caplog.at_level(logging.INFO):
        began, rest = run(scenario)
    assert rest.startswith(b"HTTP/1.1 200") and rest.endswith(b"0\r\n\r\n"), rest
    assert state["closed"] == ["late"]
    assert time.monotonic() - began < 2
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


# -- A stream ends with the token that opened it (B-442) -----------------------

@pytest.fixture
def grant(tmp_path, monkeypatch):
    """The grant as a node keeps it, the epoch's row in process memory: the
    signing middleware's secret in a tmp identity folder, epoch 0, one
    account. `app(state)`: the streams' app behind the signing middleware,
    outermost as the backend's is."""
    import auth_hmac
    import device_auth
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router, "_write", {}.__setitem__)
    monkeypatch.setattr(device_auth, "_epoch_cache", 0)
    monkeypatch.setattr(device_auth, "_account_id_cache", "an-account")
    monkeypatch.setattr(auth_hmac, "host_allowed", lambda host: True)
    path = tmp_path / ".api_secret"

    def app(state):
        signed_app = _app(state)
        signed_app.add_middleware(auth_hmac.HMACAuthMiddleware, secret_path=path)
        return signed_app
    return SimpleNamespace(secret=auth_hmac.ensure_secret(path), app=app)


def _signed_with(key) -> dict:
    """A stream's request signed with `key` (a device token, or the host's
    secret), its connection closed with its response."""
    from test_request_signing import signed
    return {**signed("GET", "/events", key=key if isinstance(key, bytes) else key.encode()), "Connection": "close"}


def _late_signed_with(key: str) -> dict:
    from test_request_signing import signed
    return {**signed("GET", "/late", key=key.encode()), "Connection": "close"}


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _open_streams() -> list:
    """Each open stream as (opened by a device token, told to end)."""
    with serving._streams_lock:
        return sorted((token is not None, scope.cancel_called) for scope, _loop, token in serving._streams)


def test_a_stream_ends_once_its_token_is_signed_out_and_one_under_the_token_of_now_stays(served, grant, caplog):
    import device_auth
    run, state = served

    async def scenario(port, server):
        old = device_auth.current_token(grant.secret)
        ended, hosts = await _open(port, "/events", _signed_with(old)), await _open(port, "/events",
                                                                                   _signed_with(grant.secret))
        for reader, _ in (ended, hosts):
            assert (await reader.readuntil(b"data: {}\n\n")).startswith(b"HTTP/1.1 200")
        # Off the loop, as the grant lane signs the others out; its word is
        # said before it answers
        new = await asyncio.to_thread(device_auth.sign_out_others, grant.secret, _digest(old))
        rest = await _rest(ended[0])
        after_sign_out = _open_streams()
        kept = await _open(port, "/events", _signed_with(new))
        assert (await kept[0].readuntil(b"data: {}\n\n")).startswith(b"HTTP/1.1 200")
        # The grant's word again with `new` still the token of now: its pass
        # on the loop runs before this thread's answer reaches it
        await asyncio.to_thread(device_auth._grant_changed)
        after_word = _open_streams()
        server.should_exit = True
        for reader, writer in (hosts, kept):
            await _rest(reader)
            writer.close()
        ended[1].close()
        return rest, after_sign_out, after_word

    with caplog.at_level(logging.INFO):
        rest, after_sign_out, after_word = run(scenario, app=grant.app)
    assert rest.endswith(b"0\r\n\r\n"), rest                   # a completed response
    assert after_sign_out == [(False, False)]                     # the host's key's stays
    assert after_word == [(False, False), (True, False)]          # and the token of now's
    said = [r.getMessage() for r in caplog.records if "event stream" in r.getMessage()]
    assert said == ["1 event stream(s) ended: the token that opened them was signed out"], said


def test_a_stream_whose_token_is_signed_out_on_its_way_to_starting_ends_at_once(served, grant):
    """Past the door under the old token, its route still on its way to the
    stream when the sign-out lands — no stream in the record for the sign-out
    to end: it ends as it starts."""
    import device_auth
    run, state = served

    async def scenario(port, server):
        old = device_auth.current_token(grant.secret)
        reader, writer = await _open(port, "/late", _late_signed_with(old))
        await state["late_asked"].wait()
        await asyncio.to_thread(device_auth.sign_out_others, grant.secret, _digest(old))
        state["late_go"].set()
        rest = await _rest(reader)
        writer.close()
        server.should_exit = True
        return rest

    rest = run(scenario, app=grant.app)
    assert rest.startswith(b"HTTP/1.1 200") and rest.endswith(b"0\r\n\r\n"), rest
    assert state["closed"] == ["late"]


def test_an_account_placed_ends_the_streams_the_one_before_it_opened(served, grant, tmp_path):
    """The account's id is in the token: a new account placed (a node made
    again, device_auth._place_account) ends a stream the token of the one
    before it opened, as a sign-out does."""
    import device_auth
    run, state = served

    async def scenario(port, server):
        reader, writer = await _open(port, "/events", _signed_with(device_auth.current_token(grant.secret)))
        assert (await reader.readuntil(b"data: {}\n\n")).startswith(b"HTTP/1.1 200")
        await asyncio.to_thread(device_auth._place_account, tmp_path / "identity", {"account_id": "another"})
        rest = await _rest(reader)
        writer.close()
        server.should_exit = True
        return rest

    rest = run(scenario, app=grant.app)
    assert rest.endswith(b"0\r\n\r\n"), rest


def test_a_listener_of_the_grant_that_fails_leaves_the_others_their_word(monkeypatch, caplog):
    """The change is made whatever a listener does: one that fails is
    logged with its traceback, and the ones after it still hear the word."""
    import device_auth
    heard = []

    def fails():
        raise RuntimeError("a listener's own fault")
    monkeypatch.setattr(device_auth, "_grant_listeners", [fails, lambda: heard.append("next")])
    with caplog.at_level(logging.ERROR):
        device_auth._grant_changed()
    assert heard == ["next"]
    assert [r.exc_info[1].args for r in caplog.records if r.exc_info] == [("a listener's own fault",)]


# -- A chat generation's stream (routers/chat.py, _run_event_stream) ----------
# Its subscriber was a queue.Queue its stream waited on in a worker thread, for
# up to the keepalive's 15 s: a stop's cancel waited for that wait to end.


async def _drain(stream, got: list) -> None:
    async for item in stream:
        got.append(item)


def test_a_chat_stream_replays_follows_its_run_and_ends_with_it():
    from routers import chat
    run = chat._LiveRun()
    run.publish("meta")

    async def main():
        got = []
        task = asyncio.create_task(_drain(chat._run_event_stream(run), got))
        await _until(lambda: run._subscribers)
        producer = threading.Thread(target=lambda: (run.publish("delta"), run.close()))
        producer.start()
        await asyncio.wait_for(task, 5)
        producer.join()
        return got

    assert asyncio.run(main()) == ["meta", "delta"]
    assert run._subscribers == []


def test_a_chat_stream_keeps_its_connection_alive_while_its_run_is_quiet(monkeypatch):
    from routers import chat
    monkeypatch.setattr(chat, "KEEPALIVE_INTERVAL_SEC", 0.05)
    run = chat._LiveRun()

    async def main():
        stream = chat._run_event_stream(run)
        first = await asyncio.wait_for(stream.__anext__(), 5)
        await stream.aclose()
        return first

    assert asyncio.run(main()) == ": keepalive\n\n"
    assert run._subscribers == []


def test_a_chat_stream_waiting_on_its_run_ends_at_once_when_cancelled():
    from routers import chat
    run = chat._LiveRun()

    async def main():
        task = asyncio.create_task(_drain(chat._run_event_stream(run), []))
        await _until(lambda: run._subscribers)
        began = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - began

    assert asyncio.run(main()) < 0.5
    assert run._subscribers == []
