# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Per-attempt middleware, with request signing as the example: it runs once per send, inside the retry layer.

The signer below is the shape the ``Middleware`` protocol exists for: an HMAC-SHA256 over the method, the path, a
timestamp, a nonce and the body. An ``httpx2.Auth`` flow runs once per call, so a retried request would carry the first
attempt's nonce, which a server that rejects replays refuses; a middleware signs every attempt afresh.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import hmac
import inspect
import itertools
import re
from typing import TYPE_CHECKING, ClassVar, cast, override

import httpx2
import pytest

from headgate import (
    CallPolicy,
    Client,
    ClientTimeoutError,
    HttpOptions,
    Json,
    Rate,
    RateBudget,
    RetryPolicy,
    TransportError,
    as_bytes,
    call_view,
    nothing,
)
from headgate._core import CallContext
from headgate.retry import Backoff, Hedge
from headgate.testing import FakeTransport, Respond, TestClock
from tests.security._web import BASE, Web
from tests.support.wire import Script

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Iterator

    from headgate import Middleware, Next
    from headgate.events import CallView, Event
    from headgate.testing import Reply

_SECRET = b"shared-secret"
_ATTEMPTS = 3


class HmacSigner:
    """Sign each attempt: ``X-Signature`` over method, path, timestamp, nonce and body, with a fresh nonce each time."""

    credential_headers: ClassVar = frozenset({"X-Nonce", "X-Timestamp", "X-Signature"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, secret: bytes) -> None:
        """Sign with *secret*; nonces and timestamps count up, so each attempt's are new."""
        self._secret = secret
        self._nonces = itertools.count(1)

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Stamp the nonce, timestamp and signature, then send."""
        nonce = str(next(self._nonces))
        request.headers["X-Nonce"] = nonce
        request.headers["X-Timestamp"] = f"1700000000{nonce}"
        request.headers["X-Signature"] = signature(self._secret, request)
        return await call_next(request)


def signature(secret: bytes, request: httpx2.Request) -> str:
    """Return the HMAC-SHA256 the signer stamps on *request*, as the server would recompute it."""
    message = b"\n".join(
        (
            request.method.encode(),
            request.url.raw_path,
            request.headers["X-Timestamp"].encode(),
            request.headers["X-Nonce"].encode(),
            request.content,
        )
    )
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _client(script: Script, *middleware: HmacSigner | Recorder | ShortCircuit) -> Client:
    """Build a client over *script* with *middleware*, retrying up to three sends."""
    return Client(
        base_url="https://api.example.test",
        policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(attempts=_ATTEMPTS)),
        http=HttpOptions(transport=script.transport()),
        middleware=middleware,
    )


class _VerifyingServer(Script):
    """A scripted network that checks each request's signature as it arrives, as the real server would."""

    def __init__(self, *responses: int) -> None:
        """Serve *responses* in order."""
        super().__init__(*responses)
        self.received: list[tuple[str, bool]] = []

    @override
    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        """Record the nonce and whether the signature verifies, then answer."""
        valid = hmac.compare_digest(request.headers["X-Signature"], signature(_SECRET, request))
        self.received.append((request.headers["X-Nonce"], valid))
        return super().__call__(request)


async def test_every_attempt_is_signed_afresh() -> None:
    """Sign each retry with a new nonce and a signature that verifies, not a replay of the first.

    The POST carries an idempotency key, which is what makes re-sending it safe.
    """
    server = _VerifyingServer(503, 503, 200)
    client = _client(server, HmacSigner(_SECRET))
    await client.post("orders", expect=nothing, body=Json({"qty": 1}), idempotency_key="order-1")

    assert server.received == [("1", True), ("2", True), ("3", True)]


class Recorder:
    """A middleware that records the order it ran in and the attempt it saw."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, name: str, log: list[tuple[str, int]]) -> None:
        """Record under *name* into *log*."""
        self._name = name
        self._log = log

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Record, then send."""
        context = CallContext.find(request)
        self._log.append((self._name, 0 if context is None else context.attempt))
        return await call_next(request)


async def test_middleware_runs_in_order_once_per_attempt() -> None:
    """Run the middleware in the order given, the first outermost, once for each send."""
    log: list[tuple[str, int]] = []
    await _client(Script(503, 200), Recorder("outer", log), Recorder("inner", log)).get("x", expect=nothing)

    assert log == [("outer", 1), ("inner", 1), ("outer", 2), ("inner", 2)]


class ShortCircuit:
    """A middleware that answers without sending."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Answer 204 without calling the rest of the chain."""
        del call_next
        return httpx2.Response(204, request=request)


async def test_a_middleware_can_answer_without_sending() -> None:
    """Return a middleware's own response, and send nothing to the network."""
    script = Script()
    await _client(script, ShortCircuit()).get("x", expect=nothing)

    assert script.sent == []


class _Silent:
    """An observer that ignores every event."""

    def notify(self, event: Event) -> None:
        """Ignore *event*."""


@pytest.mark.parametrize("count", [0, 1])
async def test_the_client_closes_the_network_under_the_middleware(count: int) -> None:
    """Close the network transport on ``aclose``, with or without middleware (and the attempt layer) above it."""
    closed: list[bool] = []

    class _Network(httpx2.MockTransport):
        """Records its own close."""

        @override
        async def aclose(self) -> None:
            closed.append(True)

    script = Script()
    middleware = (Recorder("r", []),) * count
    client = Client(
        base_url="https://api.example.test",
        policy=CallPolicy(rate=Rate.per_second(1000)),
        http=HttpOptions(transport=_Network(script)),
        observers=(_Silent(),) * count,
        middleware=middleware,
    )
    await client.aclose()

    assert closed == [True]


class _Bare:
    """A middleware that declares nothing."""

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send."""
        return await call_next(request)


class _Typo(_Bare):
    """A middleware that misspells ``credential_headers``."""

    credential_header: ClassVar = frozenset({"x-sig"})
    credential_params: ClassVar = frozenset[str]()


class _HeadersOnly(_Bare):
    """A middleware that declares only its headers."""

    credential_headers: ClassVar = frozenset({"x-sig"})


class _HeadersAsSet(_Bare):
    """A middleware that declares its headers as a mutable ``set``."""

    credential_headers: ClassVar[set[str]] = {"x-sig"}
    credential_params: ClassVar = frozenset[str]()


class _HeadersAsList(_Bare):
    """A middleware that declares its headers as a ``list``."""

    credential_headers: ClassVar[list[str]] = ["x-sig"]
    credential_params: ClassVar = frozenset[str]()


class _HeadersAsStr(_Bare):
    """A middleware that declares its headers as one ``str``."""

    credential_headers: ClassVar = "x-sig"
    credential_params: ClassVar = frozenset[str]()


class _HeadersNotNames(_Bare):
    """A middleware that declares a frozenset of something other than names."""

    credential_headers: ClassVar[frozenset[int]] = frozenset({1})
    credential_params: ClassVar = frozenset[str]()


async def _bare_function(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Stand in for a plain function used as middleware."""
    return await call_next(request)


@pytest.mark.parametrize(
    ("item", "name"),
    [
        pytest.param(_Bare(), "_Bare", id="nothing"),
        pytest.param(_Typo(), "_Typo", id="typo"),
        pytest.param(_HeadersOnly(), "_HeadersOnly", id="headers-only"),
        pytest.param(_HeadersAsSet(), "_HeadersAsSet", id="set"),
        pytest.param(_HeadersAsList(), "_HeadersAsList", id="list"),
        pytest.param(_HeadersAsStr(), "_HeadersAsStr", id="str"),
        pytest.param(_HeadersNotNames(), "_HeadersNotNames", id="not-names"),
        pytest.param(_bare_function, "_bare_function", id="function"),
        pytest.param(functools.partial(_bare_function), "partial(_bare_function)", id="partial"),
    ],
)
def test_a_middleware_that_declares_nothing_is_refused(item: object, name: str) -> None:
    """Refuse a middleware that does not declare both names as frozensets, and name it."""
    with pytest.raises(TypeError, match="must declare credential_headers and credential_params") as raised:
        Client(base_url="https://x", middleware=(cast("Middleware", item),))

    assert f"middleware {name} must" in str(raised.value)


class _PropertySigner:
    """A signing middleware that declares what it stamps through properties."""

    @property
    def credential_headers(self) -> frozenset[str]:
        """Return the header it stamps."""
        return frozenset({"X-Signature"})

    @property
    def credential_params(self) -> frozenset[str]:
        """Return no parameters."""
        return frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Stamp the signature, then send."""
        request.headers["X-Signature"] = "signed"
        return await call_next(request)


async def test_a_middleware_may_declare_through_properties() -> None:
    """Accept properties as the declaration, and withhold the header they name on a cross-origin hop."""
    web = Web({f"{BASE}/start": "https://files.example/signed"})
    async with web.client(http=HttpOptions(), middleware=(_PropertySigner(),)) as client:
        await client.get("start", expect=nothing)

    first, hop = web.sent
    assert "X-Signature" in first.headers
    assert "X-Signature" not in hop.headers


async def test_a_middleware_reads_its_call_through_call_view() -> None:
    """Read the call's route template, attempt and time left in a middleware, fresh on every send."""
    seen: list[CallView | None] = []

    class _Reader:
        credential_headers: ClassVar = frozenset[str]()
        credential_params: ClassVar = frozenset[str]()

        async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
            seen.append(call_view(request))
            return await call_next(request)

    clock = TestClock(random=lambda: 1.0)
    with clock.install():
        client = Client(
            base_url="https://h.test",
            policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(backoff=Backoff(factor=1.0)), breaker=None),
            http=HttpOptions(transport=FakeTransport().reply("GET", "/series/s1", 503, 200)),
            middleware=(_Reader(),),
        )
    series_id = "s1"
    await client.get(t"series/{series_id}", expect=nothing, deadline=30.0)

    first, second = seen
    assert first is not None
    assert second is not None
    assert (first.call.template, first.attempt, second.attempt) == ("series/{series_id}", 1, 2)
    assert first.call is second.call, "one call, the same record events carry"
    assert first.remaining == pytest.approx(30.0)
    assert clock.now > 0
    assert second.remaining == pytest.approx(30.0 - clock.now), "the time left fell by the backoff waited"
    assert call_view(httpx2.Request("GET", "https://h.test/x")) is None


async def test_a_hedged_send_reads_its_own_attempt() -> None:
    """Give each send its own attempt number, though a hedge begun meanwhile raised the call's."""
    seen: list[tuple[int, int]] = []
    hedge_began = asyncio.Event()

    class _Reader:
        credential_headers: ClassVar = frozenset[str]()
        credential_params: ClassVar = frozenset[str]()

        async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
            before = _attempt(request)
            if before == 1:
                await hedge_began.wait()
            else:
                hedge_began.set()
            seen.append((before, _attempt(request)))
            return await call_next(request)

    client = Client(
        base_url="https://h.test",
        policy=CallPolicy(
            rate=Rate.per_second(1000), retry=RetryPolicy(budget=None, hedge=Hedge(after=0.01)), breaker=None
        ),
        http=HttpOptions(transport=FakeTransport().reply("GET", "/x", 200)),
        middleware=(_Reader(),),
    )
    await client.get("x", expect=nothing)

    assert sorted(seen) == [(1, 1), (2, 2)]


def _attempt(request: httpx2.Request) -> int:
    """Return the attempt *request*'s send is, as a middleware reads it."""
    view = call_view(request)
    assert view is not None
    return view.attempt


class _SyncCall:
    """A middleware whose ``__call__`` is not a coroutine function, so its response would never be awaited."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __call__(self, request: httpx2.Request, call_next: Next) -> Awaitable[httpx2.Response]:
        return call_next(request)


def _sync_function(request: httpx2.Request, call_next: Next) -> Awaitable[httpx2.Response]:
    """Stand in for a plain function used as middleware, declared but not async."""
    return call_next(request)


def _declared[F](function: F) -> F:
    """Return *function* with empty declarations set on it, as a function middleware declares."""
    vars(function).update(credential_headers=frozenset[str](), credential_params=frozenset[str]())
    return function


@pytest.mark.parametrize(
    ("item", "name"),
    [
        pytest.param(_SyncCall(), "_SyncCall", id="sync-call"),
        pytest.param(_declared(_sync_function), "_sync_function", id="sync-function"),
        pytest.param(_declared(functools.partial(_sync_function)), "partial(_sync_function)", id="sync-partial"),
    ],
)
def test_a_middleware_that_is_not_async_is_refused(item: object, name: str) -> None:
    """Refuse at ``Client()`` a middleware whose call is not a coroutine function (T13), naming it (a partial too)."""
    with pytest.raises(TypeError, match=rf"middleware {re.escape(name)} must be an async callable, async def __call__"):
        Client(base_url="https://x", middleware=(cast("Middleware", item),))


async def test_an_async_function_middleware_and_a_partial_of_one_are_accepted() -> None:
    """Accept a declared ``async def`` function, and a ``functools.partial`` of one, as middleware."""
    seen: list[str] = []

    async def tag(request: httpx2.Request, call_next: Next, *, label: str = "plain") -> httpx2.Response:
        seen.append(label)
        return await call_next(request)

    fake = FakeTransport().reply("GET", "/x", Respond())
    middleware = (_declared(tag), _declared(functools.partial(tag, label="partial")))
    client = Client(
        base_url=BASE, middleware=cast("tuple[Middleware, ...]", middleware), http=HttpOptions(transport=fake)
    )
    async with client:
        await client.get("x", expect=nothing)

    assert seen == ["plain", "partial"]


async def test_full_url_is_filled_without_observers() -> None:
    """Fill the view's absolute, sanitized URL for a client with no observers, as for one with them."""
    seen: list[CallView | None] = []

    class _Reader:
        credential_headers: ClassVar = frozenset[str]()
        credential_params: ClassVar = frozenset[str]()

        async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
            seen.append(call_view(request))
            return await call_next(request)

    client = Client(
        base_url="https://h.test",
        policy=CallPolicy(retry=None, breaker=None),
        http=HttpOptions(transport=FakeTransport().reply("GET", "/items/a%2Fb", 200)),
        middleware=(_Reader(),),
    )
    uid = "a/b"
    await client.get(t"items/{uid}", expect=nothing, params={"api_key": "secret"})

    (view,) = seen
    assert view is not None
    assert view.call.full_url == "https://h.test/items/a%2Fb?api_key=***"


@_declared
async def _forgets_return(request: httpx2.Request, call_next: Next) -> None:
    """Send the request, and forget to return its response."""
    await call_next(request)


@_declared
async def _returns_a_dict(request: httpx2.Request, call_next: Next) -> dict[str, int]:
    """Send the request, and return its status in a dict instead of the response."""
    response = await call_next(request)
    return {"status": response.status_code}


def _not_a_response(name: str, returned: str) -> str:
    """Return the ``TypeError`` message for middleware *name* that returned a *returned*."""
    return (
        f"middleware {name} returned {returned}, not an httpx2.Response: write return await call_next(request), or "
        "return a response of its own"
    )


@pytest.mark.parametrize(
    ("middleware", "name", "returned"),
    [
        pytest.param(_forgets_return, "_forgets_return", "NoneType", id="no-return"),
        pytest.param(_returns_a_dict, "_returns_a_dict", "dict", id="dict"),
    ],
)
async def test_a_middleware_that_returns_no_response_is_refused_and_not_resent(
    middleware: object, name: str, returned: str
) -> None:
    """Raise ``TypeError`` naming the middleware and the type it returned, never its value, and send nothing again."""
    fake = FakeTransport().reply("GET", "/x", 200)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(attempts=_ATTEMPTS)),
        http=HttpOptions(transport=fake),
        middleware=(cast("Middleware", middleware),),
    )
    async with client:
        with pytest.raises(TypeError) as raised:
            await client.get("x", expect=nothing)

    assert str(raised.value) == _not_a_response(name, returned)
    assert len(fake.calls) == 1, "a mistake, not a network failure: never re-sent"


class _ForgetsAwait:
    """A middleware that returns ``call_next(request)`` without awaiting it, keeping what it returned."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Start with nothing returned."""
        self.returned: list[Awaitable[httpx2.Response]] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> Awaitable[httpx2.Response]:
        """Return the rest of the chain's coroutine, unawaited."""
        coroutine = call_next(request)
        self.returned.append(coroutine)
        return coroutine


async def test_an_unawaited_call_next_a_middleware_returns_is_refused_and_closed() -> None:
    """Refuse the coroutine a middleware returned unawaited, and close it, so Python never warns it was not awaited."""
    middleware = _ForgetsAwait()
    fake = FakeTransport().reply("GET", "/x", 200)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(attempts=_ATTEMPTS)),
        http=HttpOptions(transport=fake),
        middleware=(cast("Middleware", middleware),),
    )
    async with client:
        with pytest.raises(TypeError) as raised:
            await client.get("x", expect=nothing)

    assert str(raised.value) == _not_a_response("_ForgetsAwait", "coroutine")
    (coroutine,) = middleware.returned
    assert inspect.iscoroutine(coroutine)
    assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED
    assert fake.calls == ()


class _SyncBody(httpx2.SyncByteStream):
    """A body that can only be read without awaiting."""

    @override
    def __iter__(self) -> Iterator[bytes]:
        yield b"cached"


class _AnswersOverASyncStream:
    """A middleware that answers with a response of its own, whose body is a sync stream, after asking the network."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, *, iterated: bool) -> None:
        """Build the body from a generator of chunks when *iterated*, else over a ``SyncByteStream`` of its own."""
        self._iterated = iterated
        self.asked: list[httpx2.Response] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Ask the network, drop its answer, and answer with a body read without awaiting."""
        self.asked.append(await call_next(request))
        if self._iterated:
            return httpx2.Response(200, content=iter([b"cached"]), request=request)
        return httpx2.Response(200, stream=_SyncBody(), request=request)


@pytest.mark.parametrize("iterated", [True, False], ids=["content-iterator", "sync-byte-stream"])
@pytest.mark.parametrize("streamed", [False, True], ids=["verb", "stream"])
async def test_a_middleware_that_answers_over_a_sync_stream_is_refused_naming_it(
    *, iterated: bool, streamed: bool
) -> None:
    """Refuse a middleware's response whose body is a sync stream, naming the middleware, and close what it dropped.

    It failed above the network transport with httpx2's bare ``AssertionError``, naming nothing.
    """
    middleware = _AnswersOverASyncStream(iterated=iterated)
    fake = FakeTransport().reply("GET", "/x", 200)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(attempts=_ATTEMPTS)),
        http=HttpOptions(transport=fake),
        middleware=(cast("Middleware", middleware),),
    )
    message = (
        r"^middleware _AnswersOverASyncStream answered with a response whose stream is (IteratorByteStream|_SyncBody), "
        r"not an httpx2\.AsyncByteStream: build it with content=, text= or json=, or over an httpx2\.AsyncByteStream, "
        r"since the client reads the body without blocking$"
    )

    async def call() -> None:
        if streamed:
            async with client.stream("x"):
                pass
        else:
            await client.get("x", expect=as_bytes)

    async with client:
        with pytest.raises(TypeError, match=message):
            await call()

    assert len(fake.calls) == 1, "a mistake, not a network failure: never re-sent"
    assert [response.is_closed for response in middleware.asked] == [True]


class _LosesTheCallsExtensions:
    """A middleware that passes on a request without the call's extensions: one built afresh, or its own cleared."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, *, rebuilds: bool) -> None:
        """Build a new request when *rebuilds*, else clear the extensions of the one it is given."""
        self._rebuilds = rebuilds
        self.calls = 0

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send a copy of the request's method, URL and headers, or the request with its extensions cleared."""
        self.calls += 1
        if self._rebuilds:
            return await call_next(httpx2.Request(request.method, request.url, headers=request.headers))
        request.extensions = {}
        return await call_next(request)


@pytest.mark.parametrize(
    ("rebuilds", "message"),
    [
        pytest.param(
            True,
            "a new request without request.extensions: build it with extensions=request.extensions, or change the "
            "request in place",
            id="rebuilt",
        ),
        pytest.param(
            False,
            "its request without the call's extensions: add to request.extensions rather than replacing or clearing it",
            id="cleared",
        ),
    ],
)
async def test_a_request_without_the_calls_extensions_is_refused_before_it_is_sent(
    *, rebuilds: bool, message: str
) -> None:
    """Refuse with ``TypeError`` naming it a request a middleware passes on without the call's extensions, unsent.

    The call's state rides there: without it the cache would serve one view's entry to another, the credential guard
    would let a view's headers reach another origin, and the breaker and the call's own options would never see it.
    """
    middleware = _LosesTheCallsExtensions(rebuilds=rebuilds)
    fake = FakeTransport().reply("GET", "/x", 200)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(attempts=_ATTEMPTS)),
        http=HttpOptions(transport=fake),
        middleware=(middleware,),
    )
    async with client:
        with pytest.raises(TypeError) as raised:
            await client.get("x", expect=nothing)

    assert str(raised.value) == f"middleware _LosesTheCallsExtensions passed call_next {message}"
    assert (middleware.calls, fake.calls) == (1, ()), "a mistake, not a network failure: never sent, nor tried again"


#: Fast enough never to pace in a test.
_INSTANT = Rate.per_second(1_000_000)


@_declared
async def _asks_again(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then send it again without closing the first response."""
    await call_next(request)
    return await call_next(request)


@_declared
async def _answers_itself(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then answer with a response of its own."""
    await call_next(request)
    return httpx2.Response(204, request=request)


class _RefusedError(Exception):
    """What a middleware raises after the rest of the chain answered it."""


@_declared
async def _raises(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then raise."""
    await call_next(request)
    raise _RefusedError


@_declared
async def _rebuilds(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then return a response of its own around the body it was sent."""
    response = await call_next(request)
    return httpx2.Response(response.status_code, headers=response.headers, stream=response.stream, request=request)


@_declared
async def _answers_streamed(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then answer with a streamed body of its own, which reads from no other."""
    await call_next(request)
    return httpx2.Response(200, stream=_Streamed(), request=request)


def _capped(budget: RateBudget, *middleware: object, replies: tuple[Reply, ...] = ()) -> Client:
    """Build a client that spends *budget* and sends once, through *middleware*, to a network that answers *replies*.

    Without *replies*, it answers ``body``, in memory.
    """
    fake = FakeTransport().reply("GET", "/x", *(replies or (httpx2.Response(200, content=b"body"),)))
    return Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=fake),
        middleware=cast("tuple[Middleware, ...]", middleware),
    )


@pytest.mark.parametrize(
    ("middleware", "error"),
    [
        pytest.param(_asks_again, None, id="asks-again"),
        pytest.param(_answers_itself, None, id="answers-itself"),
        pytest.param(_answers_streamed, None, id="answers-streamed"),
        pytest.param(_forgets_return, TypeError, id="no-return"),
        pytest.param(_raises, _RefusedError, id="raises"),
    ],
)
async def test_a_response_a_middleware_drops_is_closed(middleware: object, error: type[Exception] | None) -> None:
    """Close each response the middleware was sent and did not return, so its slot comes back once the call is done.

    A streamed body of the middleware's own takes the dropped ones with it when it is closed.
    """
    budget = RateBudget(_INSTANT, max_in_flight=2)
    async with _capped(budget, middleware) as client:
        with pytest.raises(error) if error is not None else contextlib.nullcontext():
            await client.get("x", expect=nothing)

    assert budget.in_flight == 0


async def test_a_middleware_that_asks_again_under_one_slot_frees_it_at_its_deadline() -> None:
    """Give the slot back when the deadline ends a middleware that asked again while the first response held it.

    Its second send waits for the slot the first response holds, so its own call waits out its deadline; then the first
    response is closed, and the next call on the budget, from another client, gets the slot.
    """
    budget = RateBudget(_INSTANT, max_in_flight=1)
    async with _capped(budget, _asks_again) as asks, _capped(budget) as other:
        with pytest.raises(ClientTimeoutError):
            await asks.get("x", expect=nothing, deadline=0.05)
        await other.get("x", expect=nothing, deadline=1.0)

    assert budget.in_flight == 0


class _Passed(httpx2.AsyncByteStream):
    """A body passed on chunk by chunk, as a middleware wraps one to count, log or decompress it."""

    def __init__(self, inner: httpx2.AsyncByteStream) -> None:
        """Pass *inner* on."""
        self._inner = inner

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            yield chunk

    @override
    async def aclose(self) -> None:
        await self._inner.aclose()


@_declared
async def _wraps(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then return a response of its own around the body it was sent, wrapped."""
    response = await call_next(request)
    assert isinstance(response.stream, httpx2.AsyncByteStream)
    return httpx2.Response(
        response.status_code, headers=response.headers, stream=_Passed(response.stream), request=request
    )


@_declared
async def _asks_again_and_rebuilds(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request twice, then return a response of its own around the second response's body."""
    await call_next(request)
    response = await call_next(request)
    return httpx2.Response(response.status_code, headers=response.headers, stream=response.stream, request=request)


@pytest.mark.parametrize(
    "middleware",
    [
        pytest.param(_asks_again, id="asks-again"),
        pytest.param(_asks_again_and_rebuilds, id="asks-again-and-rebuilds"),
        pytest.param(_rebuilds, id="rebuilds"),
        pytest.param(_wraps, id="wraps"),
    ],
)
async def test_the_response_a_middleware_returns_is_left_open_to_stream(middleware: object) -> None:
    """Leave the response a middleware returns open and unread: it streams, holding one slot until it is closed.

    That is call_next's own, one built around a body it was sent, or a wrapper of one. A response the middleware
    dropped is closed at once, unless the body returned is a wrapper of its own making, which may read from it.
    """
    budget = RateBudget(_INSTANT, max_in_flight=2)
    async with _capped(budget, middleware) as client, client.stream("x") as stream:
        streaming = budget.in_flight
        body = b"".join([chunk async for chunk in stream.aiter_bytes()])

    assert (streaming, body, budget.in_flight) == (1, b"body", 0)


class _AsksAgainOn404:
    """A middleware that sends the request once more when the answer is a 404, as for a read that may lag a write."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send, and on a 404 send again, returning the response call_next returned last."""
        response = await call_next(request)
        if response.status_code == httpx2.codes.NOT_FOUND:
            response = await call_next(request)
        return response


async def test_nested_middlewares_that_ask_again_each_free_the_first_slot_at_once() -> None:
    """Answer through two middlewares that each ask again on a 404 under two slots: each frees its first at once."""
    budget = RateBudget(_INSTANT, max_in_flight=2)
    replies = (httpx2.Response(404), httpx2.Response(404), httpx2.Response(200, content=b"body"))
    async with _capped(budget, _AsksAgainOn404(), _AsksAgainOn404(), replies=replies) as client:
        body = await client.get("x", expect=as_bytes, deadline=1.0)

    assert (body, budget.in_flight) == (b"body", 0)


async def test_a_middleware_that_asks_again_frees_the_first_slot_while_its_answer_streams() -> None:
    """Free the first response's slot as a middleware that asked again returns, so a call beside its stream gets it."""
    budget = RateBudget(_INSTANT, max_in_flight=2)
    replies = (httpx2.Response(404), httpx2.Response(200, content=b"body"))
    async with (
        _capped(budget, _AsksAgainOn404(), replies=replies) as client,
        _capped(budget) as beside,
        client.stream("x") as stream,
    ):
        answered = await beside.get("x", expect=as_bytes, deadline=1.0)
        body = b"".join([chunk async for chunk in stream.aiter_bytes()])

    assert (answered, body, budget.in_flight) == (b"body", b"body", 0)


class _Streamed(httpx2.AsyncByteStream):
    """A body that arrives in two chunks and, like a connection's, cannot be read once closed."""

    def __init__(self) -> None:
        """Start open."""
        self._closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in (b"stream", b"ed"):
            if self._closed:
                msg = "the connection is closed"
                raise httpx2.ReadError(msg)
            yield chunk

    @override
    async def aclose(self) -> None:
        self._closed = True


def _streamed(request: httpx2.Request) -> httpx2.Response:
    """Answer *request* with a body that is not in memory, unreadable once closed."""
    return httpx2.Response(200, stream=_Streamed(), request=request)


async def test_a_body_a_middleware_wraps_is_read_in_full_before_its_slot_comes_back() -> None:
    """Read in full a streamed body the middleware wrapped, by a verb or a stream, and free its slot after it."""
    budget = RateBudget(_INSTANT, max_in_flight=1)
    async with _capped(budget, _wraps, replies=(_streamed,)) as client:
        body = await client.get("x", expect=as_bytes)
        async with client.stream("x") as stream:
            streaming = budget.in_flight
            streamed = b"".join([chunk async for chunk in stream.aiter_bytes()])

    assert (body, streaming, streamed, budget.in_flight) == (b"streamed", 1, b"streamed", 0)


@_declared
async def _answers_read(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then answer with a streamed body of its own, read before it is returned."""
    await call_next(request)
    response = httpx2.Response(200, stream=_Streamed(), request=request)
    await response.aread()
    return response


@_declared
async def _answers_from_memory(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then answer with a body of its own held in memory, unread."""
    await call_next(request)
    return httpx2.Response(200, stream=httpx2.ByteStream(b"own"), request=request)


@pytest.mark.parametrize(
    "middleware",
    [
        pytest.param(_answers_itself, id="answers-itself"),
        pytest.param(_answers_read, id="read"),
        pytest.param(_answers_from_memory, id="in-memory"),
    ],
)
async def test_a_dropped_response_is_closed_at_once_when_the_body_returned_is_read_or_in_memory(
    middleware: object,
) -> None:
    """Close a response the middleware dropped as it returns one whose body is read or in memory: none reads from it."""
    budget = RateBudget(_INSTANT, max_in_flight=2)
    async with _capped(budget, middleware) as client, client.stream("x"):
        streaming = budget.in_flight

    assert (streaming, budget.in_flight) == (0, 0)


class _FailsToClose(httpx2.AsyncByteStream):
    """A body whose close raises, as a connection reset while closing may."""

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"dropped"

    @override
    async def aclose(self) -> None:
        msg = "reset while closing"
        raise httpx2.ReadError(msg)


def _fails_to_close(request: httpx2.Request) -> httpx2.Response:
    """Answer *request* with a body whose close raises."""
    return httpx2.Response(200, stream=_FailsToClose(), request=request)


async def test_a_dropped_response_that_fails_to_close_neither_fails_nor_resends_the_call() -> None:
    """Answer with the response the middleware returned though the one it dropped failed to close, sending no more."""
    budget = RateBudget(_INSTANT, max_in_flight=2)
    fake = FakeTransport().reply("GET", "/x", _fails_to_close, httpx2.Response(200, content=b"body"))
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=RetryPolicy(attempts=_ATTEMPTS)),
        http=HttpOptions(transport=fake),
        middleware=cast("tuple[Middleware, ...]", (_asks_again,)),
    )
    async with client:
        body = await client.get("x", expect=as_bytes)

    assert (body, len(fake.calls), budget.in_flight) == (b"body", 2, 0)


@_declared
async def _answers_with_a_body_that_fails_to_close(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then answer with a streamed body of its own whose close raises."""
    await call_next(request)
    return httpx2.Response(200, stream=_FailsToClose(), request=request)


async def test_a_returned_body_that_fails_to_close_still_closes_the_responses_dropped() -> None:
    """Close the response the middleware dropped though closing the body of its own it returned raised."""
    budget = RateBudget(_INSTANT, max_in_flight=2)
    async with _capped(budget, _answers_with_a_body_that_fails_to_close) as client:
        with pytest.raises(TransportError):
            await client.get("x", expect=as_bytes)

    assert budget.in_flight == 0


class _SlowToClose(httpx2.AsyncByteStream):
    """A body whose close waits until it is cancelled, as a connection's may, saying when it began."""

    def __init__(self, closing: asyncio.Event) -> None:
        """Set *closing* when the close begins."""
        self._closing = closing

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"dropped"

    @override
    async def aclose(self) -> None:
        self._closing.set()
        await asyncio.Event().wait()


@_declared
async def _drops_two(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request twice, then answer with a response of its own."""
    await call_next(request)
    await call_next(request)
    return httpx2.Response(204, request=request)


@pytest.mark.parametrize(
    "middleware", [pytest.param(_drops_two, id="answers-itself"), pytest.param(_asks_again, id="asks-again")]
)
async def test_a_call_cancelled_while_a_dropped_response_closes_gives_every_slot_back(middleware: object) -> None:
    """Close every response when the call is cancelled while the first one dropped closes, call_next's answer too.

    The step returns nothing then, so the response the middleware returned, the second call_next gave it when it asked
    again, is closed with the rest.
    """
    closing = asyncio.Event()
    budget = RateBudget(_INSTANT, max_in_flight=2)
    replies = (
        lambda request: httpx2.Response(200, stream=_SlowToClose(closing), request=request),
        httpx2.Response(200, content=b"body"),
    )
    async with _capped(budget, middleware, replies=replies) as client:
        call = asyncio.create_task(client.get("x", expect=nothing))
        # Bounded, so a layer that never closes the dropped response fails here rather than hanging.
        async with asyncio.timeout(5.0):
            await closing.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    assert budget.in_flight == 0


class _ReturnsTask:
    """A middleware that returns a task running ``call_next(request)``, keeping the task."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Start with no task."""
        self.returned: list[asyncio.Future[httpx2.Response]] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> asyncio.Future[httpx2.Response]:
        """Return a task that sends the request, unawaited."""
        task = asyncio.ensure_future(call_next(request))
        self.returned.append(task)
        return task


async def test_a_task_a_middleware_returns_is_refused_and_cancelled() -> None:
    """Refuse the task a middleware returned, and cancel it, so the response it would get never holds a slot."""
    middleware = _ReturnsTask()
    budget = RateBudget(_INSTANT, max_in_flight=1)
    async with _capped(budget, middleware) as client:
        with pytest.raises(TypeError) as raised:
            await client.get("x", expect=nothing)
        (task,) = middleware.returned
        await asyncio.wait([task])

    assert str(raised.value) == _not_a_response("_ReturnsTask", "Task")
    assert (task.cancelled(), budget.in_flight) == (True, 0)


class _SendsAgainLater:
    """A middleware that sends the request again in a task, begun before it returns, that goes out once it has returned.

    It returns the response it was sent first, which holds the one slot the second send waits for until the call has
    read it, or a 204 of its own, built closed, once the first is closed.
    """

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, *, answers_itself: bool) -> None:
        """Return a 204 of its own when *answers_itself*, else the response it was sent."""
        self._answers_itself = answers_itself
        self.later: list[asyncio.Future[httpx2.Response]] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send, start sending again in a task, let it begin, and return."""
        response = await call_next(request)
        self.later.append(asyncio.ensure_future(call_next(request)))
        await asyncio.sleep(0)
        return httpx2.Response(204, request=request) if self._answers_itself else response


@pytest.mark.parametrize("answers_itself", [False, True], ids=["returns-its-response", "answers-itself"])
async def test_a_response_that_comes_back_once_the_calls_response_is_closed_is_closed_as_it_arrives(
    *, answers_itself: bool
) -> None:
    """Close a response a task's ``call_next`` gets once the call's response is closed: nothing reads it then.

    Its slot comes back, so the next call on the budget is not left waiting for it until its deadline.
    """
    middleware = _SendsAgainLater(answers_itself=answers_itself)
    budget = RateBudget(_INSTANT, max_in_flight=1)
    async with _capped(budget, middleware) as client:
        await client.get("x", expect=nothing, deadline=1.0)
        (later,) = middleware.later
        async with asyncio.timeout(5.0):
            late = await later

    assert (late.is_closed, budget.in_flight) == (True, 0)


class _WhenReady(httpx2.AsyncByteStream):
    """A body that lets the network answer as it is first read, then streams the response a task got from it."""

    def __init__(self, task: asyncio.Future[httpx2.Response], released: asyncio.Event) -> None:
        """Stream what *task* gets, setting *released* first; closing it leaves that response alone."""
        self._task = task
        self._released = released

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        self._released.set()
        response = await self._task
        async for chunk in response.aiter_raw():
            yield chunk


class _StreamsWhenReady:
    """A middleware that sends in a task, and returns at once a body that streams that send's response when it comes."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, released: asyncio.Event) -> None:
        """Return a body that sets *released*, which lets the network answer, as it is first read."""
        self._released = released

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Start the send in a task, let it begin, then return the body that streams its response."""
        task = asyncio.ensure_future(call_next(request))
        await asyncio.sleep(0)
        return httpx2.Response(200, stream=_WhenReady(task, self._released), request=request)


async def test_a_body_the_middleware_returns_streams_a_response_that_came_back_after_it_returned() -> None:
    """Leave open a response that comes back after the middleware returned, so the body it returned can stream it."""
    released = asyncio.Event()

    async def answer(request: httpx2.Request) -> httpx2.Response:
        await released.wait()
        return _streamed(request)

    budget = RateBudget(_INSTANT, max_in_flight=1)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=httpx2.MockTransport(answer)),
        middleware=(_StreamsWhenReady(released),),
    )
    async with client:
        body = await client.get("x", expect=as_bytes, deadline=1.0)

    assert (body, budget.in_flight) == (b"streamed", 0)


class _SendsAgainBeside:
    """A middleware that returns the response it was sent, and sends again in a task, begun first, answered later."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Start with no task."""
        self.beside: list[asyncio.Future[httpx2.Response]] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send, start sending again in a task, let it begin, and return the first response."""
        response = await call_next(request)
        self.beside.append(asyncio.ensure_future(call_next(request)))
        await asyncio.sleep(0)
        return response


async def test_a_response_that_comes_back_while_the_calls_response_is_open_is_closed_with_it() -> None:
    """Hold a response that comes back after the middleware returned until the call's response, then open, is closed.

    The call's response is call_next's own here, which reads nothing else; the late one is closed with it all the same,
    though none read it.
    """
    released = asyncio.Event()
    sends = itertools.count(1)

    async def answer(request: httpx2.Request) -> httpx2.Response:
        if next(sends) > 1:
            await released.wait()
        return _streamed(request)

    middleware = _SendsAgainBeside()
    budget = RateBudget(_INSTANT, max_in_flight=2)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=httpx2.MockTransport(answer)),
        middleware=(middleware,),
    )
    async with client, client.stream("x"):
        released.set()
        (beside,) = middleware.beside
        async with asyncio.timeout(5.0):
            late = await beside
        open_while_streamed = not late.is_closed

    assert (open_while_streamed, late.is_closed, budget.in_flight) == (True, True, 0)


#: A download whose connection drops after its first 40 bytes.
_WHOLE = b"0123456789" * 10


class _DropsMidway(httpx2.AsyncByteStream):
    """A body whose connection drops after the first 40 bytes of the download."""

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _WHOLE[:40]
        msg = "the connection dropped"
        raise httpx2.ReadError(msg)


def _from_range(request: httpx2.Request) -> httpx2.Response:
    """Answer with the download, dropping midway, or with the rest from the offset its ``Range`` header asks for."""
    if (asked := request.headers.get("Range")) is None:
        return httpx2.Response(200, stream=_DropsMidway(), request=request)
    start = int(asked.removeprefix("bytes=").removesuffix("-"))
    return httpx2.Response(206, content=_WHOLE[start:], request=request)


class _Resumed(httpx2.AsyncByteStream):
    """A body passed on as it arrives that, when its connection drops, asks for the rest and passes that on."""

    def __init__(self, first: httpx2.Response, request: httpx2.Request, call_next: Next) -> None:
        """Pass *first*'s body on; on a drop, send *request* again through *call_next* for the rest."""
        self._first = first
        self._request = request
        self._call_next = call_next

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        got = 0
        try:
            async for chunk in self._first.aiter_raw():
                got += len(chunk)
                yield chunk
        except httpx2.ReadError:
            self._request.headers["Range"] = f"bytes={got}-"
            rest = await self._call_next(self._request)
            async for chunk in rest.aiter_bytes():
                yield chunk

    @override
    async def aclose(self) -> None:
        await self._first.aclose()


@_declared
async def _resumes(request: httpx2.Request, call_next: Next) -> httpx2.Response:
    """Send the request, then return its body, resumed with a ``Range`` request if its connection drops."""
    first = await call_next(request)
    resumed = _Resumed(first, request, call_next)
    return httpx2.Response(first.status_code, headers=first.headers, stream=resumed, request=request)


async def test_a_body_the_middleware_returns_may_send_again_as_it_is_read() -> None:
    """Let the body a middleware returned call ``call_next`` as it is read, to resume a download that dropped.

    What that send gets is closed with the call's response, so every slot comes back.
    """
    budget = RateBudget(_INSTANT, max_in_flight=2)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=httpx2.MockTransport(_from_range)),
        middleware=cast("tuple[Middleware, ...]", (_resumes,)),
    )
    async with client:
        body = await client.get("x", expect=as_bytes)

    assert (body, budget.in_flight) == (_WHOLE, 0)


class _ShadowsLater:
    """A middleware that sends a shadow copy of the request from a task, once told to, after it has returned."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Start with no task, not yet told to send the copy."""
        self.go = asyncio.Event()
        self.shadows: list[asyncio.Future[httpx2.Response]] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Start a task that sends the request again once told to, then send it."""

        async def shadow() -> httpx2.Response:
            await self.go.wait()
            return await call_next(request)

        self.shadows.append(asyncio.ensure_future(shadow()))
        return await call_next(request)


async def _shadow(middleware: _ShadowsLater) -> BaseException | None:
    """Let *middleware* send its shadow copy, and return what that send raised."""
    middleware.go.set()
    (shadow,) = middleware.shadows
    async with asyncio.timeout(5.0):
        await asyncio.wait([shadow])
    return shadow.exception()


@pytest.mark.parametrize("streaming", [False, True], ids=["after-the-call", "while-its-response-streams"])
async def test_a_call_next_a_task_begins_after_the_middleware_returned_is_refused_before_it_is_sent(
    *, streaming: bool
) -> None:
    """Refuse with ``RuntimeError`` naming it a ``call_next`` a task begins once the middleware returned, unsent.

    No retry policy decided on that send, so a POST without an idempotency key would reach the server twice. The body
    the middleware returned may still call it as it is read, but a task it left running may not, even while the call's
    response is open and streams.
    """
    middleware = _ShadowsLater()
    budget = RateBudget(_INSTANT, max_in_flight=2)
    fake = FakeTransport().reply("POST", "/orders", httpx2.Response(201, content=b"created"))
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=fake),
        middleware=(middleware,),
    )
    raised: BaseException | None = None
    async with client:
        async with client.stream("orders", method="POST", body=Json({"sku": 1})):
            if streaming:
                raised = await _shadow(middleware)
        if not streaming:
            raised = await _shadow(middleware)

    assert isinstance(raised, RuntimeError)
    assert str(raised) == (
        "middleware _ShadowsLater called call_next after it returned, outside a read or the close of the body it "
        "returned: await every call_next before returning, or make it within one, awaiting there any task that makes "
        "it; send a request of its own through a client of its own"
    )
    assert (len(fake.calls), budget.in_flight) == (1, 0)


class _Releases(httpx2.AsyncByteStream):
    """A body passed on as it arrives that, as it is closed, sends a request releasing what the call leased."""

    def __init__(self, response: httpx2.Response, request: httpx2.Request, call_next: Next) -> None:
        """Pass *response*'s body on; once it is closed, send a release of *request*'s URL through *call_next*."""
        self._response = response
        self._request = request
        self._call_next = call_next
        self.released: list[httpx2.Response] = []

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._response.aiter_raw():
            yield chunk

    @override
    async def aclose(self) -> None:
        await self._response.aclose()
        url = self._request.url.copy_with(path="/release")
        self.released.append(await self._call_next(httpx2.Request("POST", url, extensions=self._request.extensions)))


class _ReleasesOnClose:
    """A middleware whose body sends a request releasing a lease as it is closed."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Start with no body returned."""
        self.bodies: list[_Releases] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send, then return the body that releases the lease as it is closed."""
        response = await call_next(request)
        body = _Releases(response, request, call_next)
        self.bodies.append(body)
        return httpx2.Response(response.status_code, headers=response.headers, stream=body, request=request)


async def test_the_body_a_middleware_returns_may_send_as_it_is_closed() -> None:
    """Let the body a middleware returned call ``call_next`` as it is closed, to release a lease.

    What that send gets is closed with the call's response, so the one slot comes back.
    """
    middleware = _ReleasesOnClose()
    budget = RateBudget(_INSTANT, max_in_flight=1)
    fake = FakeTransport().reply("GET", "/x", httpx2.Response(200, content=b"body")).reply("POST", "/release", 204)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=fake),
        middleware=(middleware,),
    )
    async with client:
        body = await client.get("x", expect=as_bytes, deadline=1.0)

    ((release,),) = [returned.released for returned in middleware.bodies]
    sent = [(call.method, call.url.path) for call in fake.calls]
    assert (body, sent, release.is_closed, budget.in_flight) == (
        b"body",
        [("GET", "/x"), ("POST", "/release")],
        True,
        0,
    )


class _SendsAgainFromItsBody(httpx2.AsyncByteStream):
    """A body that, as its first chunk is read, starts a task sending its request again once *go* is set.

    The task outlives that read: with *next_read*, the body sets *go* as its next chunk is read, and waits there for the
    task; otherwise something sets it once the call has ended.
    """

    def __init__(
        self, response: httpx2.Response, request: httpx2.Request, call_next: Next, go: asyncio.Event, *, next_read: bool
    ) -> None:
        """Pass ``one `` on, then *response*'s body, sending *request* again through *call_next* from a task."""
        self._response = response
        self._request = request
        self._call_next = call_next
        self._go = go
        self._next_read = next_read
        self.tasks: list[asyncio.Future[httpx2.Response]] = []

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.tasks.append(asyncio.ensure_future(self._send_again()))
        yield b"one "
        if self._next_read:
            self._go.set()
            await asyncio.wait(self.tasks)
        async for chunk in self._response.aiter_raw():
            yield chunk

    async def _send_again(self) -> httpx2.Response:
        """Send the request again once *go* is set."""
        await self._go.wait()
        return await self._call_next(self._request)

    @override
    async def aclose(self) -> None:
        await self._response.aclose()


class _StartsATaskFromItsBody:
    """A middleware whose body starts a task, as its first chunk is read, that sends the request again later."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, go: asyncio.Event, *, next_read: bool) -> None:
        """Return bodies whose task sends once *go* is set: by the body as it is next read, with *next_read*."""
        self._go = go
        self._next_read = next_read
        self.bodies: list[_SendsAgainFromItsBody] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send, then return the body that starts the task."""
        response = await call_next(request)
        body = _SendsAgainFromItsBody(response, request, call_next, self._go, next_read=self._next_read)
        self.bodies.append(body)
        return httpx2.Response(response.status_code, headers=response.headers, stream=body, request=request)


@pytest.mark.parametrize("next_read", [False, True], ids=["after-the-call", "in-the-next-read"])
async def test_a_call_next_from_a_task_that_outlived_the_read_it_was_started_in_is_refused(*, next_read: bool) -> None:
    """Refuse a ``call_next`` from a task the returned body started once the read it was started in has ended.

    The task could send the POST again after the call has ended, or beside a later read of the body; a read lets its
    own tasks send only while it lasts, as one the middleware left running may not.
    """
    go = asyncio.Event()
    middleware = _StartsATaskFromItsBody(go, next_read=next_read)
    budget = RateBudget(_INSTANT, max_in_flight=2)
    fake = FakeTransport().reply("POST", "/orders", httpx2.Response(201, content=b"created"))
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=fake),
        middleware=(middleware,),
    )
    async with client:
        body = await client.post("orders", body=Json({"sku": 1}), expect=as_bytes)
        go.set()
        ((task,),) = [returned.tasks for returned in middleware.bodies]
        async with asyncio.timeout(5.0):
            await asyncio.wait([task])

    refused = task.exception()
    assert isinstance(refused, RuntimeError)
    assert str(refused) == (
        "middleware _StartsATaskFromItsBody called call_next after it returned, outside a read or the close of the "
        "body it returned: await every call_next before returning, or make it within one, awaiting there any task "
        "that makes it; send a request of its own through a client of its own"
    )
    assert (body, len(fake.calls), budget.in_flight) == (b"one created", 1, 0)


def _slice(request: httpx2.Request) -> httpx2.Response:
    """Answer with the bytes of the download its ``Range`` header asks for, as ``bytes=start-end``."""
    start, end = (int(bound) for bound in request.headers["Range"].removeprefix("bytes=").split("-"))
    return httpx2.Response(206, content=_WHOLE[start : end + 1], request=request)


class _Halves(httpx2.AsyncByteStream):
    """A body that, as it is read, fetches the two halves of the download at once, in tasks, and passes them on."""

    def __init__(self, request: httpx2.Request, call_next: Next, *, group: bool) -> None:
        """Ask for the halves of *request* through *call_next*, in a ``TaskGroup`` when *group*, else ``gather``."""
        self._request = request
        self._call_next = call_next
        self._group = group

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        half = len(_WHOLE) // 2
        bounds = ((0, half - 1), (half, len(_WHOLE) - 1))
        if self._group:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(self._part(start, end)) for start, end in bounds]
            parts = [task.result() for task in tasks]
        else:
            parts = await asyncio.gather(*(self._part(start, end) for start, end in bounds))
        for part in parts:
            yield await part.aread()

    async def _part(self, start: int, end: int) -> httpx2.Response:
        """Send the request for the bytes from *start* to *end*, inclusive."""
        headers = {**self._request.headers, "Range": f"bytes={start}-{end}"}
        ranged = httpx2.Request("GET", self._request.url, headers=headers, extensions=self._request.extensions)
        return await self._call_next(ranged)


class _FetchesHalves:
    """A middleware that answers with a body fetching the download's two halves at once as it is read."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, *, group: bool) -> None:
        """Fetch them in a ``TaskGroup`` when *group*, else with ``gather``."""
        self._group = group

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Return the body that fetches the halves, sending nothing yet."""
        return httpx2.Response(200, stream=_Halves(request, call_next, group=self._group), request=request)


@pytest.mark.parametrize("group", [False, True], ids=["gather", "task-group"])
async def test_a_body_the_middleware_returns_may_send_from_tasks_it_awaits_as_it_is_read(*, group: bool) -> None:
    """Let the body a middleware returned fetch two ranges at once as it is read, in tasks that read awaits.

    Each task copies the mark of the read it was started in, which holds while that read lasts.
    """
    budget = RateBudget(_INSTANT, max_in_flight=2)
    client = Client(
        base_url=BASE,
        policy=CallPolicy(rate=budget, retry=None),
        http=HttpOptions(transport=httpx2.MockTransport(_slice)),
        middleware=(_FetchesHalves(group=group),),
    )
    async with client:
        body = await client.get("x", expect=as_bytes)

    assert (body, budget.in_flight) == (_WHOLE, 0)
