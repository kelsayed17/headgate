# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Send tracking: record, as facts, whether an attempt reached the network, connected, and how many bytes it wrote.

:class:`SendTrackingTransport` sits directly above the network transport (see :mod:`headgate._stack`) and fills the
current attempt's :class:`~headgate._core.SendProgress`. It marks the attempt dispatched as it hands it to the
network transport, past the rate budget, the middleware and a ``SigningAuth``'s signature, so a failure raised above
(a middleware's own ``ConnectError``, a signer's ``OSError``) reads as one that sent nothing and tested no origin. The
rest comes from two sources:

* httpx2's ``trace`` request extension, which httpcore2 calls at each step of a send: a TCP or Unix-socket connection
  completing marks the attempt connected, and the request head starting to go out marks it connected and counts the
  head's size as written (conservatively, at the start of the write, since a failed write may still have put bytes on
  the wire);
* a counting wrapper around the request's body stream, which counts each body chunk as the transport takes it.

The attempt a send belongs to is the one the retry layer named for it (:data:`~headgate._core.SENDING`), not whichever
attempt the call began last: a hedge begun while an earlier send waited its rate-budget turn must not take its facts.

The wrapper also keeps a one-shot body (``REPLAYABLE_BODY`` is ``False``) from going out twice, whichever layer asks:
httpcore2's pool, which moves a request a GOAWAY proved unprocessed to a new connection and reads its body again, or
any layer above that sends the request again. The second pass raises :class:`BodyNotReplayableError` instead of
sending the body empty. An in-memory body (``httpx2.ByteStream``, such as one an auth flow buffered) can always be
read again, so it is never refused.

A transport that neither calls the trace nor reads the body stream (a custom or test transport) reports nothing, and
the retry layer falls back to judging by the exception's type.

This is the one place a client calls the network transport it was given, so it is where a transport of your own is
judged by what its send returns: one that cannot be awaited, and a response over a sync stream, raise ``TypeError``
naming the transport.
"""

import inspect
from typing import TYPE_CHECKING, Final, override

import httpx2

from headgate._core import BodyLengthError, CallContext, SendProgress, Slot, declared_length, named, progress_of
from headgate.retry._policy import REPLAYABLE_BODY

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable


__all__ = ["BodyNotReplayableError", "SendTrackingTransport"]

#: The request extension httpcore2 calls with each step of a send.
_TRACE: Final = "trace"

#: The trace steps that mean a new connection was obtained.
_CONNECTED_STEPS: Final = ("connect_tcp.complete", "connect_unix_socket.complete")

#: The trace step that means the request head is being written.
_HEAD_STEP: Final = "send_request_headers.started"

#: Bytes an HTTP/1.1 head spends around each header line (``": "`` and CRLF), and around the request line.
_LINE_OVERHEAD: Final = 4

#: Set on a call's context once its one-shot body has been read, so no later send reads it again.
_BODY_READ: Final = Slot[bool]("one_shot_body_read")

type _Trace = Callable[[str, dict[str, object]], Awaitable[None]]


def head_size(request: httpx2.Request) -> int:
    """Return the size of *request*'s head as HTTP/1.1 writes it: the request line and every header line."""
    target = request.url.raw_path
    size = len(request.method) + len(target) + len(b"HTTP/1.1") + _LINE_OVERHEAD
    return size + sum(len(name) + len(value) + _LINE_OVERHEAD for name, value in request.headers.raw)


class BodyNotReplayableError(httpx2.TransportError):
    """A layer below the retry layer asked for a one-shot request body a second time, which was refused."""


class _CountingStream(httpx2.AsyncByteStream):
    """A request body stream that counts each chunk into the attempt's progress as the transport takes it.

    Given the call's *one_shot* context, it refuses to be read once the call's body already was. It holds the body to
    the length *request*'s ``Content-Length`` states, whoever set it (a hook, a middleware, the call), raising
    :class:`~headgate._core.BodyLengthError` when it runs past that length or ends short of it, before the server has
    the whole of it: h11 raised its own error for either, outside headgate's, and curl sent the request as given.
    """

    def __init__(
        self,
        stream: httpx2.AsyncByteStream,
        progress: SendProgress,
        one_shot: CallContext | None,
        request: httpx2.Request,
    ) -> None:
        """Count the chunks of *stream*, *request*'s body, into *progress*."""
        self._stream = stream
        self._progress = progress
        self._one_shot = one_shot
        self._request = request
        self._length = declared_length(request)

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        if (context := self._one_shot) is not None:
            if context.get(_BODY_READ) is not None:
                msg = "the request body is a one-shot stream, so it cannot be sent again"
                raise BodyNotReplayableError(msg)
            context.put(_BODY_READ, value=True)
        chunks = self._stream if self._length is None else self._held_to(self._length)
        async for chunk in chunks:
            self._progress.add_sent(len(chunk))
            yield chunk

    async def _held_to(self, length: int) -> AsyncIterator[bytes]:
        """Yield the body's chunks, each once the next shows the body does not run past *length*.

        A server that has the whole length it was told takes the request as it was cut short, so a body that runs past
        it is refused while the last of that length is still held back.

        :raises BodyLengthError: for a body that runs past *length*, or ends short of it.
        """
        read, held = 0, b""
        async for chunk in self._stream:
            if not chunk:
                continue
            read += len(chunk)
            if read > length:
                msg = f"its body runs past its Content-Length, {length} bytes"
                raise BodyLengthError(msg, request=self._request)
            if held:
                yield held
            held = chunk
        if read < length:
            msg = f"its body ends at {read} bytes, short of its Content-Length, {length} bytes"
            raise BodyLengthError(msg, request=self._request)
        if held:
            yield held

    @override
    async def aclose(self) -> None:
        """Close the wrapped stream."""
        await self._stream.aclose()


def _tracer(request: httpx2.Request, progress: SendProgress, chained: _Trace | None) -> _Trace:
    """Return a trace callback recording *request*'s send into *progress*, then calling *chained* if there is one."""

    async def trace(name: str, info: dict[str, object]) -> None:
        if name.endswith(_CONNECTED_STEPS):
            progress.mark_connected()
        elif name.endswith(_HEAD_STEP):
            progress.mark_connected()
            progress.add_sent(head_size(request))
        if chained is not None:
            await chained(name, info)

    return trace


class SendTrackingTransport(httpx2.AsyncBaseTransport):
    """Record each send's dispatch, connection and written bytes on the call's context. See the module docstring."""

    def __init__(self, *, transport: httpx2.AsyncBaseTransport) -> None:
        """Track the sends made through *transport*."""
        self._transport = transport

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        context = CallContext.find(request)
        if context is None:
            return await self._send(request)
        progress = progress_of(context)
        stream = request.stream
        chained = request.extensions.get(_TRACE)
        if isinstance(stream, httpx2.AsyncByteStream):
            one_shot = context.get(REPLAYABLE_BODY) is False and not isinstance(stream, httpx2.ByteStream)
            request.stream = _CountingStream(stream, progress, context if one_shot else None, request)
        request.extensions[_TRACE] = _tracer(request, progress, chained)
        progress.mark_dispatched(context.remaining())
        try:
            response = await self._send(request)
        finally:
            request.stream = stream
            if chained is None:
                del request.extensions[_TRACE]
            else:
                request.extensions[_TRACE] = chained
        if response.status_code == httpx2.codes.TOO_MANY_REQUESTS:
            # The origin's pushback, which records nothing: the wait it asks for is the client's (see
            # CallContext.earliest_send_left).
            progress.mark_throttled()
        return response

    async def _send(self, request: httpx2.Request) -> httpx2.Response:
        """Send *request* on the network transport, the one place a client calls the transport it was given.

        A plain ``def`` may return the coroutine of another transport's send (``super()``'s), so the call is judged by
        what it returns, not by how it is written.

        :raises TypeError: naming the transport, for a call that returns what cannot be awaited (a ``Response``, from a
            ``def`` that answers at once), and for a response whose stream is not async, where httpx2 raised a bare
            ``AssertionError``.
        """
        sending = self._transport.handle_async_request(request)
        if not inspect.isawaitable(sending):
            msg = (
                f"the transport {type(self._transport).__qualname__} returned {named(sending)} from "
                "handle_async_request, which cannot be awaited: write async def handle_async_request(self, request), "
                "since the client awaits the response it returns"
            )
            raise TypeError(msg)
        response = await sending
        if not isinstance(response.stream, httpx2.AsyncByteStream):
            msg = (
                f"the transport {type(self._transport).__qualname__} answered with a response whose stream is "
                f"{named(response.stream)}, not an httpx2.AsyncByteStream: build it with content=, text= or json=, or "
                "over an httpx2.AsyncByteStream, since the client reads the body without blocking"
            )
            raise TypeError(msg)
        return response

    @override
    async def aclose(self) -> None:
        """Close the wrapped transport."""
        await self._transport.aclose()
