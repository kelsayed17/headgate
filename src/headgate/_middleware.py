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
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Protocol, override

import httpx2

from headgate._auth import SIGNER_EXT, SigningAuth, signed, unsigned
from headgate._core import CredentialCarrier
from headgate._options import _hook_name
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
    around the same body, are left open and unread.

    What the middleware returns must be a response: anything else (``None`` from a forgotten ``return``, the unawaited
    ``call_next(request)``, a task running it) is a mistake, refused with ``TypeError`` rather than taken for a network
    failure and sent again. A coroutine it returned is closed first, so Python does not warn that it was never awaited,
    and a task is cancelled, so the response it would get never holds a slot.
    """

    async def step(request: httpx2.Request) -> httpx2.Response:
        answered: list[httpx2.Response] = []

        async def tracked(sent: httpx2.Request) -> httpx2.Response:
            response = await call_next(sent)
            answered.append(response)
            return response

        result: object = None
        try:
            result = await middleware(request, tracked)
        finally:
            await _close_dropped(answered, result)
        if not isinstance(result, httpx2.Response):
            if isinstance(result, Coroutine):
                result.close()
            elif isinstance(result, asyncio.Future):
                result.cancel()
            msg = (
                f"middleware {_hook_name(middleware)} returned {type(result).__name__}, not an httpx2.Response: write "
                "return await call_next(request), or return a response of its own"
            )
            raise TypeError(msg)
        return result

    return step


async def _close_dropped(answered: list[httpx2.Response], result: object) -> None:
    """Close each response in *answered* that the middleware did not return as *result*: at once, or with *result*.

    One whose body is *result*'s own is left open. The rest are closed with *result* when its body is one the
    middleware made itself, shared by none of them, and neither read (closed) nor in memory: such a body may wrap one of
    them, to count, log or decompress it. Otherwise (call_next's own response, one around its body, or no response)
    they are closed at once, since nothing reads from them then; cut short (the call cancelled while one closes), that
    closes *result* too, since the step then returns nothing.
    """
    if not isinstance(result, httpx2.Response):
        await _close_all(answered)
        return
    stream = result.stream
    dropped = [response for response in answered if response.stream is not stream]
    if (
        dropped
        # No response call_next returned has the body returned: the middleware made it.
        and len(dropped) == len(answered)
        and not result.is_closed
        and isinstance(stream, httpx2.AsyncByteStream)
        and not isinstance(stream, httpx2.ByteStream)
    ):
        result.stream = _ClosesDropped(stream, dropped)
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


class _ClosesDropped(httpx2.AsyncByteStream):
    """The body of the response a middleware returned, which closes the responses it dropped once it is closed."""

    def __init__(self, stream: httpx2.AsyncByteStream, dropped: list[httpx2.Response]) -> None:
        """Stream *stream*, and close each of *dropped* after it."""
        self._stream = stream
        self._dropped = dropped

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            yield chunk

    @override
    async def aclose(self) -> None:
        """Close the body, then each dropped response, even if closing the body raised."""
        try:
            await self._stream.aclose()
        finally:
            await _close_all(self._dropped)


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
            # Vetted again unless the guard admitted this very origin: a request a middleware moved, or built afresh
            # (no mark), or a retry or a hedge of one it moved before the guard had admitted the move.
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
