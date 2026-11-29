# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The events a client emits to its observers: one ``CallStarted``, an ``AttemptFinished`` per send, ``CallFinished``.

Every event names its call with the same ``CallInfo``: the method, the URL as error messages name it (credentials
redacted), the t-string route template, and a call id. Durations are on the clock the client was built with.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import gc
from types import MethodType
from typing import TYPE_CHECKING, Any, cast, override

import httpx2
import pytest

from headgate import (
    Auth,
    CallPolicy,
    Client,
    HttpOptions,
    QueryParamAuth,
    Rate,
    RetryPolicy,
    TransportError,
    UpstreamStatusError,
    as_bytes,
    nothing,
)
from headgate.events import AttemptFinished, CallFinished, CallInfo, CallStarted, Event
from headgate.health import observer_failures
from headgate.testing import FakeTransport, Reply, TestClock
from tests.support.events import Recorder

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine

_BASE = "https://api.example.test/v1"
#: The key a stream block's own lookup fails on.
_NO_SUCH_KEY = "id"
_RATE = Rate.per_second(1000)
#: How long each send takes on the test clock.
_SEND_TIME = 0.25


class _Broken:
    """An observer that raises on every event."""

    def notify(self, event: Event) -> None:
        """Raise."""
        raise RuntimeError(type(event).__name__)


def _get(path: str, *replies: Reply) -> FakeTransport:
    """Return a fake network answering ``GET /v1/<path>`` with *replies*."""
    return FakeTransport().reply("GET", f"/v1/{path}", *replies)


class _Dropped(httpx2.AsyncByteStream):
    """A response body whose connection drops after its first chunk."""

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"abc"
        msg = "connection reset"
        raise httpx2.ReadError(msg)


def _dropping(request: httpx2.Request) -> httpx2.Response:
    """Answer 200 with a body whose connection drops part-way."""
    return httpx2.Response(200, stream=_Dropped(), request=request)


def _client(
    fake: FakeTransport,
    *observers: Recorder | _Broken,
    policy: CallPolicy | None = None,
    auth: Auth | None = None,
) -> Client:
    """Build a client over *fake* reporting to *observers*."""
    return Client(
        base_url=_BASE,
        auth=auth,
        policy=dataclasses.replace(policy or CallPolicy(), rate=_RATE),
        http=HttpOptions(transport=fake),
        observers=observers,
    )


async def test_a_call_reports_its_start_each_send_and_its_end_under_one_call_info() -> None:
    """Emit started, finished-attempt, finished, all naming the call's sanitized URL and route template."""
    recorder = Recorder()
    series_id = "GDP/real"
    client = _client(_get("series/GDP%2Freal"), recorder, auth=QueryParamAuth({"api_key": "secret"}))
    await client.get(t"series/{series_id}", expect=nothing, params={"token": "t0k"})

    started, attempt, finished = recorder.events
    assert isinstance(started, CallStarted)
    assert isinstance(attempt, AttemptFinished)
    assert isinstance(finished, CallFinished)
    info = started.call
    assert info == CallInfo(
        method="GET",
        url="series/GDP%2Freal",
        template="series/{series_id}",
        full_url=f"{_BASE}/series/GDP%2Freal?token=***",
        call_id=info.call_id,
    )
    assert attempt == AttemptFinished(call=info, attempt=1, status_code=200, elapsed=attempt.elapsed)
    assert finished == CallFinished(call=info, status_code=200, attempts=1, elapsed=finished.elapsed)
    assert "secret" not in repr(recorder.events)
    assert "t0k" not in repr(recorder.events)


async def test_a_str_url_has_no_route() -> None:
    """Report no route template for a ``str`` URL, which has none."""
    recorder = Recorder()
    await _client(_get("series"), recorder).get("series", expect=nothing)
    started = recorder.events[0]
    assert isinstance(started, CallStarted)
    assert started.call.template is None


async def test_each_retry_is_its_own_attempt() -> None:
    """Report every send as an attempt, numbered from one, and the call's total."""
    recorder = Recorder()
    await _client(_get("x", 503, 503, 200), recorder).get("x", expect=nothing)

    attempts = [event for event in recorder.events if isinstance(event, AttemptFinished)]
    assert [(event.attempt, event.status_code) for event in attempts] == [(1, 503), (2, 503), (3, 200)]
    finished = recorder.events[-1]
    assert isinstance(finished, CallFinished)
    assert finished.attempts == len(attempts)


def _key(cls: type) -> str:
    """Return the key *cls*'s failures are counted under: its module and qualified name."""
    return f"{cls.__module__}.{cls.__qualname__}"


def _refuse(request: httpx2.Request) -> httpx2.Response:
    """Fail the connection."""
    msg = "connection refused"
    raise httpx2.ConnectError(msg, request=request)


async def test_a_failed_call_reports_the_error_types() -> None:
    """Name what a send raised on its attempt, and the ``ClientError`` the call raised on its end."""
    recorder = Recorder()
    with pytest.raises(TransportError):
        await _client(_get("x", _refuse), recorder, policy=CallPolicy(retry=None)).get("x", expect=nothing)

    _, attempt, finished = recorder.events
    assert isinstance(attempt, AttemptFinished)
    assert (attempt.status_code, attempt.error) == (None, "ConnectError")
    assert isinstance(finished, CallFinished)
    assert (finished.status_code, finished.error) == (None, "TransportError")


async def test_an_undeclared_status_reports_both_the_status_and_the_error() -> None:
    """Report the final status and the error the status ladder raised for it."""
    recorder = Recorder()
    with pytest.raises(UpstreamStatusError):
        await _client(_get("x", 404), recorder).get("x", expect=nothing)

    finished = recorder.events[-1]
    assert isinstance(finished, CallFinished)
    assert (finished.status_code, finished.error) == (404, "UpstreamStatusError")


async def test_durations_are_measured_on_the_clients_clock() -> None:
    """Measure each send and the whole call on the clock the client was built with."""
    clock = TestClock()

    def slow(request: httpx2.Request) -> httpx2.Response:
        clock.advance(_SEND_TIME)
        return httpx2.Response(200, request=request)

    recorder = Recorder()
    with clock.install():
        client = _client(_get("x", slow), recorder, policy=CallPolicy(retry=RetryPolicy(attempts=1)))
    await client.get("x", expect=nothing)

    _, attempt, finished = recorder.events
    assert isinstance(attempt, AttemptFinished)
    assert isinstance(finished, CallFinished)
    assert attempt.elapsed == _SEND_TIME
    assert finished.elapsed == _SEND_TIME


async def test_a_failing_observer_never_breaks_the_call() -> None:
    """Complete the call, deliver to the other observers, and count the failures in ``headgate.health``."""
    before = observer_failures().get(_key(_Broken), 0)
    recorder = Recorder()
    body = await _client(_get("x"), _Broken(), recorder).get("x", expect=as_bytes)

    assert body == b""
    assert len(recorder.events) == len(("started", "attempt", "finished"))
    assert observer_failures()[_key(_Broken)] == before + len(recorder.events)


async def test_a_streamed_get_reports_its_start_and_end() -> None:
    """Report a ``stream`` call like any other, its status included."""
    recorder = Recorder()
    client = _client(_get("f", httpx2.Response(200, content=b"abc")), recorder)
    async with client.stream("f") as stream:
        chunks = [chunk async for chunk in stream.aiter_bytes()]

    assert b"".join(chunks) == b"abc"
    finished = recorder.events[-1]
    assert isinstance(finished, CallFinished)
    assert (finished.status_code, finished.error) == (200, None)


async def test_an_error_of_the_stream_blocks_own_is_not_the_calls() -> None:
    """Report a stream whose block raised its own exception as the success the exchange was."""
    recorder = Recorder()
    client = _client(_get("f", httpx2.Response(200, content=b"abc")), recorder)
    with pytest.raises(KeyError):
        async with client.stream("f"):
            raise KeyError(_NO_SUCH_KEY)

    finished = recorder.events[-1]
    assert isinstance(finished, CallFinished)
    assert (finished.status_code, finished.error) == (200, None)


async def test_a_network_failure_mid_stream_is_the_calls_error() -> None:
    """Report a network failure while the body arrives as the call's ``TransportError``."""
    recorder = Recorder()
    client = _client(_get("f", _dropping), recorder)
    with pytest.raises(TransportError):
        async with client.stream("f") as stream:
            _ = [chunk async for chunk in stream.aiter_bytes()]

    finished = recorder.events[-1]
    assert isinstance(finished, CallFinished)
    assert (finished.status_code, finished.error) == (200, "TransportError")


async def test_a_client_without_observers_emits_nothing_and_still_works() -> None:
    """Send normally with no observers installed."""
    fake = _get("x")
    await Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), http=HttpOptions(transport=fake)).get(
        "x", expect=nothing
    )
    assert len(fake.calls) == 1


class _AsyncObserver:
    """An observer whose ``notify`` is a coroutine function: each event would be dropped, never awaited."""

    async def notify(self, event: Event) -> None:
        """Stand in for an observer that awaits a sink."""
        del event


class _AsyncCall:
    """An object whose ``__call__`` is async: no coroutine function, though each call makes a coroutine."""

    async def __call__(self, event: Event) -> None:
        """Stand in for a sink that is awaited."""
        del event


class _CallsAsync:
    """An observer whose ``notify`` is an object whose ``__call__`` is async."""

    def __init__(self) -> None:
        """Notify through an async callable object."""
        self.notify = _AsyncCall()


async def _send_to(sink: str, event: Event) -> None:
    """Stand in for an async sink, which ``functools.partial`` binds."""
    del sink, event


class _PartlyAsync:
    """An observer whose ``notify`` is a ``functools.partial`` of an async function."""

    notify = functools.partial(_send_to, "metrics")


class _PartlyCallsAsync:
    """An observer whose ``notify`` is a ``functools.partial`` of an object whose ``__call__`` is async."""

    def __init__(self) -> None:
        """Notify through a partial of an async callable object."""
        self.notify = functools.partial(_AsyncCall())


class _Awaiting:
    """A decorator written as a class, whose async ``__call__`` awaits the method it holds, bound as methods are."""

    def __init__(self, method: Callable[..., Awaitable[None]]) -> None:
        """Hold *method*."""
        self._method = method

    def __get__(self, instance: object, owner: type | None = None) -> Callable[..., Coroutine[Any, Any, None]]:
        """Bind to *instance*, as a function does."""
        return self if instance is None else MethodType(self, instance)

    async def __call__(self, *args: object) -> None:
        """Await the method."""
        await self._method(*args)


class _ClassDecoratedObserver:
    """An observer whose ``notify`` is a method behind a decorator written as a class, whose ``__call__`` is async."""

    @_Awaiting
    async def notify(self, event: Event) -> None:
        """Stand in for an observer that awaits a sink."""
        del event


@pytest.mark.parametrize(
    "observer",
    [_AsyncObserver(), _CallsAsync(), _PartlyAsync(), _PartlyCallsAsync(), _ClassDecoratedObserver()],
    ids=[
        "coroutine-function",
        "async-callable-object",
        "partial-of-an-async-function",
        "partial-of-an-async-object",
        "method-behind-an-async-decorator-class",
    ],
)
def test_an_observer_whose_notify_is_async_is_refused(observer: object) -> None:
    """Refuse at ``Client()`` an observer whose ``notify`` is async in any shape (T13), naming it and what to write.

    An object whose ``__call__`` is async passed, and every event it was given was dropped, unawaited; a partial of one
    passed too, and each event counted as a failure, as did a method behind a decorator written as a class whose
    ``__call__`` is async.
    """
    message = (
        rf"^observer {type(observer).__name__}'s notify is async, so its events would be dropped unawaited: write "
        r"def notify\(self, event\), and hand slow work to a queue or a task$"
    )
    with pytest.raises(TypeError, match=message):
        Client(base_url="https://x", observers=(cast("Any", observer),))


def _in_a_task[S, E](notify: Callable[[S, E], Coroutine[object, object, None]]) -> Callable[[S, E], None]:
    """Run an async *notify* as a task of its own, behind a plain function that ``functools.wraps`` names after it."""
    tasks: set[asyncio.Task[None]] = set()

    @functools.wraps(notify)
    def handed_off(self: S, event: E) -> None:
        task = asyncio.get_running_loop().create_task(notify(self, event))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    return handed_off


class _HandsOff:
    """An observer whose async ``notify`` a plain decorator hands to a task, as the guide says to hand slow work."""

    def __init__(self) -> None:
        """Receive nothing yet."""
        self.events: list[Event] = []

    @_in_a_task
    async def notify(self, event: Event) -> None:
        """Receive *event*, in a task of its own."""
        self.events.append(event)


async def test_an_observer_whose_plain_notify_hands_an_async_one_to_a_task_is_taken() -> None:
    """Take a ``notify`` that is a plain function, though the function it wraps is async, and receive every event.

    ``functools.wraps`` names what a wrapper wraps, not what calling it returns: this one returns nothing.
    """
    observer, recorder = _HandsOff(), Recorder()
    before = observer_failures().get(_key(_HandsOff), 0)
    await _client(_get("x"), cast("Any", observer), recorder).get("x", expect=as_bytes)
    await asyncio.sleep(0)

    assert observer.events == recorder.events
    assert observer_failures().get(_key(_HandsOff), 0) == before


class _Queued:
    """An observer whose plain ``notify`` returns the coroutine its queue's ``put`` makes, as a lambda of it would."""

    def __init__(self) -> None:
        """Queue onto an empty queue."""
        self.queue: asyncio.Queue[Event] = asyncio.Queue()

    def notify(self, event: Event) -> Coroutine[object, object, None]:
        """Return the put, which nothing awaits."""
        return self.queue.put(event)


@pytest.mark.filterwarnings("error")
async def test_an_observer_whose_notify_returns_a_coroutine_fails_each_event_and_the_call_goes_on() -> None:
    """Count each event a coroutine nobody awaits would drop, closed unrun, so Python warns of nothing; the call ends.

    Each was dropped silently: no count, only Python's warning that a coroutine was never awaited.
    """
    queued, recorder = _Queued(), Recorder()
    before = observer_failures().get(_key(_Queued), 0)
    body = await _client(_get("x"), cast("Any", queued), recorder).get("x", expect=as_bytes)
    gc.collect()

    assert body == b""
    assert queued.queue.empty()
    assert observer_failures()[_key(_Queued)] == before + len(recorder.events)
