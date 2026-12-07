# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Per-attempt middleware: caller code that sees, and may change, every request each time it is sent.

:class:`MiddlewareTransport` sits inside the retry layer and above the cache (see :mod:`headgate._stack`), so a
middleware runs once per attempt. Middleware run in the order the client's ``middleware=`` lists them, the first
outermost; each calls ``call_next`` to continue, or returns a response of its own to stop there. A signature that must
be fresh on every attempt belongs in a :class:`~headgate.SigningAuth`, not a middleware: a second
:class:`MiddlewareTransport`, with no middleware, signs each attempt with it below the rate budget, after its wait, and
before the credential guard runs again (see :data:`~headgate._auth.SIGNER_EXT`).

**Credentials a middleware adds stay on trusted origins**, because every middleware declares them. The client's
credential guard (:class:`~headgate.security.CredentialGuard`) runs as a request hook, before the transport stack, so it
cannot see what a middleware adds or what a ``SigningAuth`` signs per attempt; :class:`MiddlewareTransport` runs it
again below the last middleware and the signature, on every attempt of every hop.
A middleware declares the headers and query parameters it stamps (``credential_headers`` and ``credential_params``, the
shape every headgate auth has, empty when it stamps none), and has them removed from a hop addressed to any origin other
than ``base_url``'s and ``SecurityOptions.trusted_origins``. ``Client()`` refuses a middleware that declares neither.

**A host a middleware sends to is vetted too.** Over a network transport that does not pin (a custom one, or a test's
fake network), the SSRF guard's check is a request hook as well, which a middleware's change of host comes after, so it
runs again below the last middleware, after the credential guard, on an attempt whose origin the guard has not admitted
(one left where the hook vetted it is not looked up twice, and a retry or a hedge of a moved one is vetted where it
goes); the default and curl transports vet the host they connect to themselves.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Generator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final, Protocol, override

import httpx2

from headgate._auth import SIGNER_EXT, SigningAuth, signed, unsigned
from headgate._core import CallContext, CredentialCarrier, callable_name, named
from headgate.security._transport import VETTED_ORIGIN

if TYPE_CHECKING:
    from headgate._core import Clock

__all__ = ["Middleware", "MiddlewareTransport", "Next"]

type Next = Callable[[httpx2.Request], Awaitable[httpx2.Response]]
"""Send a request through the rest of the stack, returning its response."""


class Middleware(CredentialCarrier, Protocol):
    """Handle one attempt of a request: change it, then ``await call_next(request)``, or answer it outright.

    A middleware declares the credentials it adds (a signature, a key) with two members, as class attributes or
    properties: ``credential_headers: frozenset[str]``, the names of the headers it sets (compared case-insensitively),
    and ``credential_params: frozenset[str]``, the names of the query parameters it sets. An empty frozenset means it
    stamps none of that kind. The client withholds them from any untrusted origin, a cross-origin redirect hop included
    (see the module docstring). ``Client()`` refuses a middleware that does not declare both, or is not async, and one
    that declares ``User-Agent``, ``Content-Type``, an ``Accept`` header or one httpx2 sets itself (``Host``, ...),
    which is never a credential: it may set such a header without declaring it.

    A request it builds in place of the one it was given carries ``extensions=request.extensions``, where the call's
    state rides, and the one it changes keeps them: ``call_next`` refuses a request without them. Once the middleware
    has returned, ``call_next`` works only within a read or the close of the body it returned (to resume a download,
    fetch two ranges at once, or release a lease), from the task doing it or one it started there that has not
    outlived it; from any other, such as a task the middleware left running, it raises ``RuntimeError``. A request of
    its own beside the call's (a token refresh, a shadow copy) goes through a client of its own.
    """

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Return the response for *request*, usually ``await call_next(request)``."""
        ...


def _link(middleware: Middleware, call_next: Next) -> Next:
    """Return a step that runs *middleware* with *call_next* as the rest of the chain.

    Each response *call_next* returned that the middleware does not return (it asked again, answered with one of its
    own, returned nothing or raised) is closed, giving back its connection and its ``max_in_flight`` slot: once the
    middleware has returned, or, when it returns a streamed body of its own making, with that one, since such a body
    (one that counts, logs or decompresses another) may read from one it dropped. The one it returns, and one it built
    around the same body, are left open and unread. One that comes back after the middleware returned, to a
    ``call_next`` it left running in a task or one the body it returned makes as it is read, is closed with the response
    it returned, which may read it, or as it arrives once that one is closed (or when it returned none).

    What the middleware returns must be a response: anything else (``None`` from a forgotten ``return``, the unawaited
    ``call_next(request)``, a task running it) is a mistake, refused with ``TypeError`` rather than taken for a network
    failure and sent again. A coroutine it returned is closed first, so Python does not warn that it was never awaited,
    and a task is cancelled, so the response it would get never holds a slot. So is a response whose body is a sync
    stream (``content=`` given an iterator, or an ``httpx2.SyncByteStream``), which the client cannot read without
    blocking, as a custom transport's is.

    What it passes on must carry the call's state in ``request.extensions`` (its :class:`~headgate._core.CallContext`
    and the headers the call set), which the cache, the credential guard, the breaker and the call's options read: a
    request without the call's own context, a new one or its own with its extensions replaced or cleared, is refused
    with ``TypeError`` before anything is sent. A ``call_next`` begun after the middleware returned is refused too, with
    ``RuntimeError``, unless it is begun within a read or the close of the body it returned, which still lasts
    (:data:`_READING`): one a task the middleware left running begins, or one a task begins after the read it was
    started in ended, is a send no retry policy decided on, a POST without an idempotency key sent twice.
    """

    async def step(request: httpx2.Request) -> httpx2.Response:
        context = CallContext.find(request)
        answered: list[httpx2.Response] = []
        tie: _Tie | None = None

        async def tracked(sent: httpx2.Request) -> httpx2.Response:
            if tie is not None and not _within(tie):
                msg = (
                    f"middleware {callable_name(middleware)} called call_next after it returned, outside a read or the "
                    "close of the body it returned: await every call_next before returning, or make it within one, "
                    "awaiting there any task that makes it; send a request of its own through a client of its own"
                )
                raise RuntimeError(msg)
            if CallContext.find(sent) is not context:
                fix = (
                    "a new request without request.extensions: build it with extensions=request.extensions, or change "
                    "the request in place"
                    if sent is not request
                    else "its request without the call's extensions: add to request.extensions rather than replacing "
                    "or clearing it"
                )
                msg = f"middleware {callable_name(middleware)} passed call_next {fix}"
                raise TypeError(msg)
            response = await call_next(sent)
            if tie is None:
                answered.append(response)
            else:
                # Back after the middleware returned: the body it returned may read it, so it is closed with that one.
                await tie.take(response)
            return response

        result: object = None
        try:
            result = await middleware(request, tracked)
        finally:
            tie, dropped = _tie(answered, result)
            await _close_dropped(dropped, result)
        if not isinstance(result, httpx2.Response):
            if isinstance(result, Coroutine):
                result.close()
            elif isinstance(result, asyncio.Future):
                result.cancel()
            msg = (
                f"middleware {callable_name(middleware)} returned {type(result).__name__}, not an httpx2.Response: "
                "write return await call_next(request), or return a response of its own"
            )
            raise TypeError(msg)
        if not isinstance(result.stream, httpx2.AsyncByteStream):
            # httpx2 asserts this above the network transport, so it raised a bare AssertionError naming nothing.
            msg = (
                f"middleware {callable_name(middleware)} answered with a response whose stream is "
                f"{named(result.stream)}, not an httpx2.AsyncByteStream: build it with content=, text= or json=, or "
                "over an httpx2.AsyncByteStream, since the client reads the body without blocking"
            )
            raise TypeError(msg)
        return result

    return step


def _tie(answered: list[httpx2.Response], result: object) -> tuple[_Tie, list[httpx2.Response]]:
    """Tie to *result* what is closed with it, and return that tie and the responses in *answered* to close at once.

    One whose body is *result*'s own is left open. One that comes back later is tied to *result* while it is open, and
    closed as it arrives once *result* is closed, or when *result* is no response, or one already read (closed) or not
    async. The rest of *answered* are tied to it too when its body is one the middleware made itself, shared by none of
    them and not in memory: such a body may wrap one of them, to count, log or decompress it. Otherwise (call_next's
    own response, one around its body, or no response) they are closed at once, since nothing reads from them then.
    """
    if not isinstance(result, httpx2.Response):
        return _Tie([], closed=True), answered
    stream = result.stream
    dropped = [response for response in answered if response.stream is not stream]
    if result.is_closed or not isinstance(stream, httpx2.AsyncByteStream):
        return _Tie([], closed=True), dropped
    # No response call_next returned has the body returned, which is not in memory: the middleware made it.
    made = len(dropped) == len(answered) and not isinstance(stream, httpx2.ByteStream)
    tie = _Tie(dropped if made else [])
    result.stream = _ClosesTied(stream, tie)
    return tie, [] if made else dropped


async def _close_dropped(dropped: list[httpx2.Response], result: object) -> None:
    """Close *dropped* at once; cut short (the call cancelled while one closes), close *result* too.

    The step then returns nothing, so nothing else would close *result*, nor what is tied to it.
    """
    if not isinstance(result, httpx2.Response):
        await _close_all(dropped)
        return
    try:
        await _close_all(dropped)
    except BaseException:
        await _close(result)
        raise


async def _close_all(responses: list[httpx2.Response]) -> None:
    """Close each of *responses*; cut short (the call cancelled while one closes), close every one before raising."""
    try:
        for response in responses:
            await _close(response)
    except BaseException:
        for response in responses:
            await _close(response)
        raise


async def _close(response: httpx2.Response) -> None:
    """Close *response*: a failure to close one the middleware threw away must not fail the call, nor re-send it."""
    with contextlib.suppress(httpx2.HTTPError):
        await response.aclose()


class _Tie:
    """The responses closed with the one a middleware returned, once that one is closed (see :func:`_link`)."""

    __slots__ = ("_closed", "_responses")

    def __init__(self, responses: list[httpx2.Response], *, closed: bool = False) -> None:
        """Hold *responses*; when *closed*, the response they would be closed with is closed already, or none."""
        self._responses = responses
        self._closed = closed

    async def take(self, response: httpx2.Response) -> None:
        """Close *response* with the rest, or at once when they are closed already."""
        if self._closed:
            await _close(response)
        else:
            self._responses.append(response)

    async def close(self) -> None:
        """Close each response held, and from now on each one taken, as it is taken."""
        self._closed = True
        await _close_all(self._responses)


class _Step:
    """One read or the close of the body a middleware returned, which is on while it lasts (see :data:`_READING`)."""

    __slots__ = ("on", "tie")

    def __init__(self, tie: _Tie) -> None:
        """Begin a read or the close of the body *tie* belongs to."""
        self.tie = tie
        self.on = True


#: The read or the close of a body a middleware returned that this context runs within, set by :class:`_ClosesTied`
#: around each step of its iteration and around its close, and switched off as it ends: a ``call_next`` begun after its
#: middleware returned is that body's own only while it names the body's tie and is on. A task started within it copies
#: it, so one that read awaits (``gather``, a ``TaskGroup``) may send, and one that outlives it may not; a task the
#: middleware started before it returned copied its context without it.
_READING: Final = ContextVar[_Step | None]("headgate_middleware_reading", default=None)


def _within(tie: _Tie) -> bool:
    """Return whether this context runs within a read or the close, still lasting, of the body *tie* belongs to."""
    step = _READING.get()
    return step is not None and step.on and step.tie is tie


@contextlib.contextmanager
def _marked(tie: _Tie) -> Generator[None]:
    """Run the block as a read or the close of the body *tie* belongs to, switched off as the block ends."""
    step = _Step(tie)
    token = _READING.set(step)
    try:
        yield
    finally:
        step.on = False
        _READING.reset(token)


class _ClosesTied(httpx2.AsyncByteStream):
    """The body of the response a middleware returned, which closes the responses tied to it once it is closed."""

    def __init__(self, stream: httpx2.AsyncByteStream, tie: _Tie) -> None:
        """Stream *stream*, and close what *tie* holds after it."""
        self._stream = stream
        self._tie = tie

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        chunks = aiter(self._stream)
        while True:
            # Marked for one step at a time, as the body makes its chunk: held across a yield, it would be the reader's.
            with _marked(self._tie):
                chunk = await anext(chunks, None)
            if chunk is None:
                return
            yield chunk

    @override
    async def aclose(self) -> None:
        """Close the body, then each response tied to it, even if closing the body raised.

        The body may send as it closes (to release a lease), as it may while it is read.
        """
        try:
            with _marked(self._tie):
                await self._stream.aclose()
        finally:
            await self._tie.close()


class MiddlewareTransport(httpx2.AsyncBaseTransport):
    """Run a request through *middleware*, in order, then the signer and *guards*, then the transport below.

    The signer is the client's own :class:`~headgate.SigningAuth`, if it has one. It signs each attempt of a request
    its flow marked (:data:`~headgate._auth.SIGNER_EXT`) as the last middleware passes it on, when the credential
    guard trusts where it goes; the stack builds this layer twice, once for the middleware and once, below the rate
    budget, for the signer (see :mod:`headgate._stack`). ``aclose`` closes the transport below.
    """

    def __init__(
        self,
        *,
        transport: httpx2.AsyncBaseTransport,
        middleware: tuple[Middleware, ...],
        guards: tuple[Callable[[httpx2.Request], Awaitable[None]], ...],
        signer: tuple[SigningAuth, Clock, Callable[[httpx2.Request], bool]] | None,
        vets: tuple[Callable[[httpx2.Request], Awaitable[None]], ...] = (),
    ) -> None:
        """Chain *middleware* before *signer*, *guards* and *transport*, once, so each attempt only walks the chain.

        *signer* is the client's auth when it is a ``SigningAuth``, with the client's wall clock, which each signature
        is made at, and the credential guard's ``trusts``: only its marks are signed, since the guard withholds only
        what the client's auth declares, and only on a hop the guard trusts, since on any other it would withhold the
        signature but could not take out what ``sign`` wrote into the body. *guards*
        run in order on what the last middleware passes on, once it is signed: the client's credential guard. *vets*
        run after them on a request whose origin the SSRF guard has not admitted (its mark,
        :data:`~headgate.security._transport.VETTED_ORIGIN`, names another or none): the guard's vetting, when the
        network transport does not pin.
        """
        self._transport = transport

        async def guarded(request: httpx2.Request) -> httpx2.Response:
            sent = request
            if signer is not None:
                auth, wall_clock, trusts = signer
                # A hop to an origin the guard does not trust goes unsigned, as the guard would send it.
                if request.extensions.get(SIGNER_EXT) is auth and trusts(request):
                    sent = await signed(auth, request, wall_clock())
                else:
                    unsigned(request)
            for guard in guards:
                await guard(sent)
            # Vetted again unless the guard admitted this very origin: a request a middleware moved, in place or built
            # afresh, or a retry or a hedge of one it moved before the guard had admitted the move.
            if vets and sent.extensions.get(VETTED_ORIGIN) != httpx2.Origin(sent.url):
                for vet in vets:
                    await vet(sent)
            return await transport.handle_async_request(sent)

        chain: Next = guarded
        for item in reversed(middleware):
            chain = _link(item, chain)
        self._chain = chain

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await self._chain(request)

    @override
    async def aclose(self) -> None:
        """Close the wrapped transport."""
        await self._transport.aclose()
