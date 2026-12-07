# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``Client.stream``: a response read as it arrives, through the same stack and failure ladder as a verb."""

from __future__ import annotations

import asyncio
import re
import sys
from typing import TYPE_CHECKING, Any, Final, assert_type, cast, override

import httpx2
import pytest

from headgate import (
    BreakerPolicy,
    CallPolicy,
    Client,
    ClientError,
    ClientTimeoutError,
    HttpOptions,
    Json,
    Rate,
    TransportError,
    UpstreamStatusError,
)
from headgate._body import DEFAULT_MAX_RESPONSE_BYTES
from headgate.errors import RefusedError, ResponseParseError, ResponseTooLargeError
from headgate.streaming import DEFAULT_MAX_EVENT_SIZE, Stream
from tests.support.breakers import failures

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine
    from pathlib import Path

    from headgate import ResponseCheck

_HOST = "x.test"
_BASE = f"https://{_HOST}"
_RATE = Rate.per_second(100)

#: A cap far below the streamed body, and a body far past it.
_SMALL_CAP = 100
_BIG_BODY = 5000

#: An error message is a bounded snippet plus a short prefix, whatever the size of the error body.
_MESSAGE_BOUND = 1000

#: A deadline short enough to pass while a test's handler waits, and a wait well past it.
_SHORT_DEADLINE = 0.05
_LONG_WAIT = 0.3

_SSE = {"content-type": "text/event-stream"}

type Handler = Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]


def _client(
    handler: Handler,
    *,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    response_check: ResponseCheck | None = None,
) -> Client:
    """Build a client over an async in-memory *handler*; a *response_check* turns redirect-following off."""
    http = HttpOptions(
        transport=httpx2.MockTransport(handler),
        max_response_bytes=max_response_bytes,
        response_check=response_check,
        follow_redirects=response_check is None,
    )
    return Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), http=http)


async def _drain(client: Client, on_chunk: Callable[[bytes], object] = len) -> None:
    """Stream ``f`` from *client* to its end, handing each chunk to *on_chunk* as it arrives."""
    async with client.stream("f") as stream:
        async for chunk in stream.aiter_bytes():
            on_chunk(chunk)


async def _drain_events(client: Client, max_event_size: int | None) -> None:
    """Read every event of ``events`` from *client*, with events up to *max_event_size* bytes."""
    async with client.stream("events") as stream:
        async for _ in stream.aiter_events(max_event_size=max_event_size):
            pass


def _answer(response: httpx2.Response) -> Handler:
    """Return a handler answering every request with a copy of *response*."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            response.status_code, headers=response.headers, content=response.content, request=request
        )

    return handle


class _Body(httpx2.AsyncByteStream):
    """A response body produced chunk by chunk, optionally failing after its chunks, recording whether it was closed."""

    def __init__(self, *chunks: bytes, then: Exception | None = None, gate: asyncio.Event | None = None) -> None:
        """Yield *chunks*; before the last, wait for *gate*; after them, raise *then*."""
        self._chunks = chunks
        self._then = then
        self._gate = gate
        self.closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, chunk in enumerate(self._chunks):
            if self._gate is not None and index == len(self._chunks) - 1:
                await self._gate.wait()
            yield chunk
        if self._then is not None:
            raise self._then

    @override
    async def aclose(self) -> None:
        self.closed = True


def _streaming(body: _Body, headers: dict[str, str] | None = None) -> Handler:
    """Return a handler answering 200 with *body* streamed."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers=headers, stream=body, request=request)

    return handle


async def test_a_body_larger_than_the_response_cap_streams_through() -> None:
    """Check that a stream is not held to the buffered-body cap."""
    client = _client(_answer(httpx2.Response(200, content=b"x" * _BIG_BODY)), max_response_bytes=_SMALL_CAP)
    async with client.stream("big.csv") as stream:
        body = b"".join([chunk async for chunk in stream.aiter_bytes()])
    assert len(body) == _BIG_BODY


async def test_the_head_is_exposed_with_the_request_id() -> None:
    """Expose the status, the headers and the upstream's request id."""
    headers = {"x-request-id": "req-1", "x-extra": "yes"}
    async with _client(_answer(httpx2.Response(201, headers=headers))).stream("jobs", method="POST") as stream:
        assert (stream.status_code, stream.headers["x-extra"], stream.request_id) == (201, "yes", "req-1")
        assert stream.last_event_id is None


async def test_lines_are_iterated_without_their_endings() -> None:
    """Iterate the body as text lines."""
    async with _client(_answer(httpx2.Response(200, content=b"a,b\r\nc,d\n"))).stream("f.csv") as stream:
        assert [line async for line in stream.aiter_lines()] == ["a,b", "c,d"]


async def test_a_large_error_body_is_read_only_to_a_snippet() -> None:
    """Raise a non-2xx on entering the block, reading only a bounded head of its error body."""
    client = _client(_answer(httpx2.Response(400, content=b"bad " * 50_000)))
    with pytest.raises(UpstreamStatusError) as raised:
        async with client.stream("big.csv"):
            pytest.fail("the block runs only for a 2xx")
    assert raised.value.status_code == httpx2.codes.BAD_REQUEST
    assert len(str(raised.value)) < _MESSAGE_BOUND


async def test_a_redirect_that_is_not_followed_raises() -> None:
    """Raise a 3xx the call does not follow, since only a 2xx opens a stream."""
    client = _client(_answer(httpx2.Response(302, headers={"location": "/elsewhere"})))
    with pytest.raises(UpstreamStatusError) as raised:
        async with client.stream("f", follow_redirects=False):
            pytest.fail("the block runs only for a 2xx")
    assert raised.value.status_code == httpx2.codes.FOUND


async def test_a_response_check_runs_on_the_head_before_the_block() -> None:
    """Refuse a stream through the response check before the caller's block runs."""
    client = _client(
        _answer(httpx2.Response(200, content=b"data")),
        response_check=lambda resp: RefusedError("no") if resp.status_code == httpx2.codes.OK else None,
    )
    with pytest.raises(UpstreamStatusError, match="no"):
        async with client.stream("f"):
            pytest.fail("a refused stream never opens")
    with pytest.raises(ValueError, match="response_check"):
        async with client.stream("f", follow_redirects=True):
            pytest.fail("a refusing client never follows redirects")


async def test_a_5xx_that_outlasts_retries_raises_and_a_retried_one_opens() -> None:
    """Raise a 503 surviving every retry; open the stream when a retry succeeds."""
    sent: list[int] = []

    async def flaky(request: httpx2.Request) -> httpx2.Response:
        sent.append(1)
        status = 503 if len(sent) == 1 else 200
        return httpx2.Response(status, content=b"ok", request=request)

    async with _client(flaky).stream("f") as stream:
        assert [chunk async for chunk in stream.aiter_bytes()] == [b"ok"]
    assert len(sent) == len(("503", "200"))
    with pytest.raises(UpstreamStatusError) as raised:
        async with _client(_answer(httpx2.Response(503))).stream("f"):
            pytest.fail("the block runs only for a 2xx")
    assert raised.value.status_code == httpx2.codes.SERVICE_UNAVAILABLE


async def test_a_second_stream_works_after_a_failed_one() -> None:
    """Release a failed stream's connection, so the next one runs."""
    statuses = iter((404, 200))

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(next(statuses), content=b"ok", request=request)

    client = _client(handle)
    with pytest.raises(UpstreamStatusError):
        async with client.stream("a"):
            pytest.fail("the block runs only for a 2xx")
    async with client.stream("b") as stream:
        assert await anext(stream.aiter_bytes()) == b"ok"


async def test_the_response_is_closed_when_the_block_exits_unread() -> None:
    """Close the response on leaving the block, even when the body was not read to its end."""
    body = _Body(b"one", b"two")
    async with _client(_streaming(body)).stream("f") as stream:
        assert await anext(stream.aiter_bytes()) == b"one"
        assert not body.closed
    assert body.closed
    with pytest.raises(httpx2.StreamError):
        await anext(stream.aiter_bytes())


async def test_a_network_failure_mid_body_raises_from_the_iteration_and_counts_against_the_host() -> None:
    """Raise ``TransportError`` from the iteration, after the earlier chunks, and charge the host's breaker."""
    body = _Body(b"head", then=httpx2.ReadError("connection reset"))
    received: list[bytes] = []
    client = _client(_streaming(body))
    with pytest.raises(TransportError) as raised:
        await _drain(client, received.append)
    assert received == [b"head"]
    assert not isinstance(raised.value, ClientTimeoutError)
    assert isinstance(raised.value.__cause__, httpx2.ReadError)
    assert failures(client, _HOST) == 1


async def test_a_timeout_mid_body_raises_a_client_timeout() -> None:
    """Map a read timeout while the body arrives onto ``ClientTimeoutError``."""
    body = _Body(b"head", then=httpx2.ReadTimeout("slow"))
    with pytest.raises(ClientTimeoutError):
        await _drain(_client(_streaming(body)))


async def test_an_error_of_the_callers_own_passes_through_and_charges_nothing() -> None:
    """Let an exception the caller raises in the block propagate unchanged, charging the host nothing."""

    class _MineError(Exception):
        """The caller's own failure."""

    client = _client(_answer(httpx2.Response(200)))
    with pytest.raises(_MineError):
        async with client.stream("f"):
            raise _MineError
    assert failures(client, _HOST) == 0


async def _fail_while_handling(client: Client) -> None:
    """Raise ``KeyError`` from the stream's block while handling a ``ValueError``, its context suppressed."""
    async with client.stream("f"):
        try:
            int("x")
        except ValueError:
            msg = "id"
            raise KeyError(msg) from None


async def test_an_error_of_the_callers_own_keeps_its_context() -> None:
    """Raise the caller's exception with the context it was raised in, not one the client added."""
    with pytest.raises(KeyError) as raised:
        await _fail_while_handling(_client(_answer(httpx2.Response(200))))
    assert raised.value.__suppress_context__
    assert isinstance(raised.value.__context__, ValueError)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(FileNotFoundError(2, "No such file", "out.csv"), id="an-os-error"),
        pytest.param(TimeoutError(), id="a-timeout-of-its-own"),
        pytest.param(httpx2.ReadError("another client's read"), id="an-httpx2-error"),
        pytest.param(httpx2.InvalidURL("another URL"), id="an-invalid-url"),
    ],
)
async def test_a_network_like_error_of_the_callers_own_is_not_the_streams(error: Exception) -> None:
    """Let an ``OSError`` or httpx2 error the block raises itself propagate unchanged, charging the host nothing."""
    client = Client(
        base_url=_BASE,
        policy=CallPolicy(rate=_RATE, breaker=BreakerPolicy(failure_threshold=1)),
        http=HttpOptions(transport=httpx2.MockTransport(_answer(httpx2.Response(200, content=b"ok")))),
    )
    with pytest.raises(type(error)) as raised:
        async with client.stream("f"):
            raise error
    assert raised.value is error
    assert failures(client, _HOST) == 0
    async with client.stream("f") as stream:
        assert [chunk async for chunk in stream.aiter_bytes()] == [b"ok"]


async def test_the_deadline_bounds_opening_the_stream() -> None:
    """Raise ``ClientTimeoutError`` when the response head does not arrive within the deadline."""

    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(_LONG_WAIT)
        return httpx2.Response(200, request=request)

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        async with _client(slow).stream("f", deadline=_SHORT_DEADLINE):
            pytest.fail("the stream never opens")


async def test_the_deadline_does_not_bound_reading_the_body() -> None:
    """Read a body for longer than the deadline once the stream is open."""
    gate = asyncio.Event()
    body = _Body(b"a", b"b", gate=gate)
    async with _client(_streaming(body)).stream("f", deadline=_SHORT_DEADLINE) as stream:
        chunks = stream.aiter_bytes()
        assert await anext(chunks) == b"a"
        await asyncio.sleep(_SHORT_DEADLINE * 2)
        gate.set()
        assert await anext(chunks) == b"b"


async def test_events_are_parsed_as_they_arrive() -> None:
    """Yield each event as soon as its blank line arrives, with its event name, data, id and retry."""
    gate = asyncio.Event()
    body = _Body(b"event: tick\nid: 7\nretry: 1500\ndata: one\ndata: two\n\n", b"data: three\n\n", gate=gate)
    async with _client(_streaming(body, _SSE)).stream("events") as stream:
        events = stream.aiter_events()
        first = await anext(events)
        assert (first.event, first.data, first.id, first.retry) == ("tick", "one\ntwo", "7", 1500)
        assert stream.last_event_id == "7"
        gate.set()
        second = await anext(events)
        assert (second.event, second.data, second.id) == ("message", "three", "7")
        assert [event async for event in events] == []


async def test_the_last_event_id_is_none_until_the_server_sends_one() -> None:
    """Keep ``None`` through events without an id, then the id, then ``""`` once the server resets it."""
    body = _Body(b"data: a\n\n", b"id: 3\ndata: b\n\n", b"id\ndata: c\n\n")
    async with _client(_streaming(body, _SSE)).stream("events") as stream:
        seen = [stream.last_event_id async for _ in stream.aiter_events()]
    assert seen == [None, "3", ""]


async def test_a_block_without_data_yields_nothing_but_its_id_is_kept() -> None:
    """Skip a heartbeat (``event: ping``, ``retry:``, ``id:`` alone) and keep the id it sets, as a browser does."""
    body = _Body(b"event: ping\n\nretry: 10\n\nid: 9\n\n", b"data: a\n\n")
    async with _client(_streaming(body, _SSE)).stream("events") as stream:
        events = [(event.data, event.id) async for event in stream.aiter_events()]
        assert stream.last_event_id == "9"
    assert events == [("a", "9")]


async def test_the_reconnection_time_is_the_last_the_server_set() -> None:
    """Report ``None`` before any ``retry:``, then the last one read, in seconds, a ``retry:`` alone included."""
    body = _Body(b"data: a\n\n", b"retry: 2500\n\n", b"data: b\n\n")
    async with _client(_streaming(body, _SSE)).stream("events") as stream:
        assert stream.reconnect_after is None
        seen = [(event.data, event.retry, stream.reconnect_after) async for event in stream.aiter_events()]
    assert seen == [("a", None, None), ("b", None, 2.5)]
    assert not hasattr(stream, "retry")


async def test_events_split_anywhere_across_chunks_parse_whole() -> None:
    """Join a BOM, a UTF-8 character and a CRLF that arrive split across chunks."""
    body = _Body(b"\xef\xbb", b"\xbfdata: \xc3", b"\xa9t\xc3\xa9\r", b"\n\r", b"\ndata: b\r", b"\r")
    async with _client(_streaming(body, _SSE)).stream("events") as stream:
        assert [event.data async for event in stream.aiter_events()] == ["été", "b"]


async def test_events_are_utf_8_whatever_the_charset() -> None:
    """Decode an event stream as UTF-8, as the grammar requires, under a ``charset`` that names another."""
    headers = {"content-type": "text/event-stream; charset=iso-8859-1"}
    handler = _answer(httpx2.Response(200, headers=headers, content="data: café\n\n".encode()))
    async with _client(handler).stream("events") as stream:
        assert [event.data async for event in stream.aiter_events()] == ["café"]


async def test_a_stream_resumes_after_the_last_event_id() -> None:
    """Send ``Last-Event-ID`` when re-opening with the id the previous stream saw, and none for an empty one."""
    seen: list[str | None] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("last-event-id"))
        return httpx2.Response(200, headers=_SSE, content=b"id: 41\ndata: x\n\n", request=request)

    client = _client(handle)
    async with client.events("events", headers={"x-trace": "1"}) as stream:
        last = [event.id async for event in stream.aiter_events()][-1]
    async with client.events("events", last_event_id=last):
        pass
    async with client.events("events", last_event_id=""):
        pass
    assert seen == [None, "41", None]


def test_stream_takes_no_last_event_id() -> None:
    """Leave ``last_event_id=`` to ``events()``, the server-sent event entry, where ``stream()`` took it too."""
    with pytest.raises(TypeError, match="last_event_id"):
        _client(_answer(httpx2.Response(200))).stream("events", **cast("Any", {"last_event_id": "7"}))


async def test_last_event_id_replaces_one_the_headers_set_in_another_case() -> None:
    """Send one ``Last-Event-ID``, *last_event_id*'s, however ``headers=`` spelled its own."""
    seen: list[list[str]] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get_list("last-event-id"))
        return httpx2.Response(200, headers=_SSE, request=request)

    async with _client(handle).events("events", last_event_id="7", headers={"last-event-id": "3"}):
        pass
    assert seen == [["7"]]


async def test_events_require_an_event_stream() -> None:
    """Refuse to read events from a response that does not declare ``text/event-stream``."""
    async with _client(_answer(httpx2.Response(200, json={"a": 1}))).stream("events") as stream:
        with pytest.raises(ResponseParseError, match="application/json") as raised:
            stream.aiter_events()
    assert raised.value.status_code == httpx2.codes.OK
    async with _client(_answer(httpx2.Response(200))).stream("events") as stream:
        with pytest.raises(ResponseParseError, match="none"):
            stream.aiter_events()


async def test_an_oversized_event_is_too_large_and_charges_nothing() -> None:
    """Raise ``ResponseTooLargeError`` for an event past the size limit, charging the host nothing."""
    body = _Body(b"data: " + b"x" * _BIG_BODY + b"\n\n")
    client = _client(_streaming(body, _SSE))
    with pytest.raises(ResponseTooLargeError, match="server-sent event"):
        await _drain_events(client, _SMALL_CAP)
    assert failures(client, _HOST) == 0


async def test_a_network_failure_mid_events_is_a_transport_error() -> None:
    """Map a network failure while events arrive onto ``TransportError``."""
    body = _Body(b"data: a\n\n", then=httpx2.RemoteProtocolError("peer closed"))
    client = _client(_streaming(body, _SSE))
    with pytest.raises(TransportError):
        await _drain_events(client, None)
    assert failures(client, _HOST) == 1


async def test_the_block_receives_a_stream() -> None:
    """Hand the block a :class:`~headgate.streaming.Stream`, its status already known."""
    async with _client(_answer(httpx2.Response(200))).stream("f") as stream:
        assert_type(stream, Stream)
        assert stream.status_code == httpx2.codes.OK


async def test_a_stream_honors_the_policy_breaker() -> None:
    """Refuse to open a stream to a host whose breaker is open."""
    client = Client(
        base_url=_BASE,
        policy=CallPolicy(rate=_RATE),
        http=HttpOptions(transport=httpx2.MockTransport(_answer(httpx2.Response(503)))),
    )
    for _ in range(BreakerPolicy().failure_threshold):
        with pytest.raises(UpstreamStatusError):
            async with client.stream("f"):
                pass
    with pytest.raises(ClientError, match="circuit breaker open"):
        async with client.stream("f"):
            pass


# --- The method and the body ---

#: Each ``method=`` ty takes for a stream, ``None`` leaving it out for the GET it defaults to.
_STREAM_METHODS: Final = (None, "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "QUERY")

#: Each ``body=`` a probe gives a stream, as its source writes it (``None`` leaving it out), and the value it passes.
_STREAM_BODIES: Final = {None: None, "Json({'q': 1})": Json({"q": 1}), "None": None}


def _stream_call(method: str | None, body: str | None) -> str:
    """Return the source of a ``stream()`` call on ``c`` with *method* and *body*, leaving out each that is ``None``."""
    method_keyword = "" if method is None else f", method={method!r}"
    body_keyword = "" if body is None else f", body={body}"
    return f'c.stream("x"{method_keyword}{body_keyword})'


async def _refused_at_runtime(method: str | None, body: str | None) -> bool:
    """Return whether ``stream()`` refuses *method* with *body* where it is called; enter and leave it when not."""
    options: dict[str, Any] = {} if method is None else {"method": method}
    if body is not None:
        options["body"] = _STREAM_BODIES[body]
    try:
        opened = _client(_answer(httpx2.Response(200))).stream("x", **options)
    except TypeError:
        return True
    async with opened:
        pass
    return False


async def _refused_by_ty(calls: list[str], tmp_path: Path) -> tuple[set[str], str]:
    """Return those of *calls*, on a ``Client`` ``c`` and a ``Method`` ``method``, that ty reports, and its output."""
    module = tmp_path / "probe.py"
    head = "from headgate import Client, Json, Method\n\n\ndef probe(c: Client, method: Method) -> None:\n"
    module.write_text(head + "".join(f"    {call}\n" for call in calls))
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "ty", "check", "--output-format", "concise", str(module)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate()
    out = stdout.decode()
    # The calls start on the probe's fifth line.
    return {calls[int(line) - 5] for line in re.findall(r"probe\.py:(\d+):\d+: error", out)}, out


async def test_ty_and_the_runtime_refuse_a_body_on_the_same_streams(tmp_path: Path) -> None:
    """Refuse ``body=`` on a GET or HEAD stream in ty and at runtime alike, ``None`` included, and take it on the rest.

    Every ``method=`` ty takes is checked both ways, the GET a stream defaults to included. A wrapper typed on
    ``Method`` forwards its method, and a body beside it only once it has narrowed the method to one that takes a body.
    """
    calls = {_stream_call(method, body): (method, body) for method in _STREAM_METHODS for body in _STREAM_BODIES}
    forwarded = ['c.stream("x", method=method)', 'c.stream("x", method=method, body=Json({"q": 1}))']
    typed, out = await _refused_by_ty([*calls, *forwarded], tmp_path)
    run = {call for call, (method, body) in calls.items() if await _refused_at_runtime(method, body)}

    refused = {call for call, (method, body) in calls.items() if method in {None, "GET", "HEAD"} and body is not None}
    assert {'c.stream("x", body=None)', "c.stream(\"x\", method='HEAD', body=Json({'q': 1}))"} <= refused
    assert typed == {*refused, forwarded[1]}, out
    assert run == refused


async def _iterated(opened: object) -> None:
    """Iterate *opened* with ``async for``, as code that left out ``async with`` does."""
    async for _ in cast("Any", opened):
        pass


async def _awaited(opened: object) -> None:
    """Await *opened*, as code that left out ``async with`` does."""
    await cast("Any", opened)


#: What the refusal says to iterate inside the block, for each entry, as a pattern.
_READS: Final = {
    "stream": r"stream\.aiter_bytes\(\), aiter_lines\(\) or aiter_events\(\)",
    "events": r"stream\.aiter_events\(\)",
}


@pytest.mark.parametrize("entry", ["stream", "events"])
@pytest.mark.parametrize(("spelling", "misuse"), [("async for", _iterated), ("await", _awaited)], ids=["for", "await"])
async def test_a_stream_iterated_or_awaited_without_async_with_says_to_write_it(
    entry: str, spelling: str, misuse: Callable[[object], Coroutine[None, None, None]]
) -> None:
    """Refuse ``async for`` over ``stream()`` or ``events()``, and ``await`` of either, saying to write ``async with``.

    Nothing is sent, and the refusal says what to write, where Python's own named a private class of contextlib's.
    """
    sent: list[httpx2.Request] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, request=request)

    entered = rf"client\.{entry}\(\.\.\.\)"
    written = rf"write async with {entered} as stream: and iterate {_READS[entry]} inside the block"
    with pytest.raises(TypeError, match=rf"^{entered} opens with async with, not {spelling}: {written}$"):
        await misuse(getattr(_client(handle), entry)("feed"))
    assert sent == []


# --- Exact shapes ---

#: The chunk size a caller asks for.
_CHUNK = 4


async def test_bytes_come_in_the_chunk_size_asked_for() -> None:
    """Re-chunk the body to *chunk_size* bytes when the caller asks for it."""
    client = _client(_answer(httpx2.Response(200, content=b"0123456789")))
    async with client.stream("f") as stream:
        chunks = [chunk async for chunk in stream.aiter_bytes(chunk_size=_CHUNK)]
    assert chunks == [b"0123", b"4567", b"89"]


@pytest.mark.parametrize("size", [0, -1])
@pytest.mark.parametrize(
    ("method", "option"),
    [("aiter_bytes", "chunk_size"), ("aiter_lines", "max_line_size"), ("aiter_events", "max_event_size")],
)
async def test_a_size_below_1_is_refused_at_the_call(method: str, option: str, size: int) -> None:
    """Refuse a size below 1 where the iterator is asked for: no chunk is that small, and no line or event fits."""
    handler = _answer(httpx2.Response(200, headers=_SSE, content=b"data: a\n\n"))
    async with _client(handler).stream("events") as stream:
        with pytest.raises(
            ValueError, match=rf"^{option}= takes a number of \w+, an int of at least 1, .* \(got {size}\)$"
        ):
            getattr(stream, method)(**{option: size})


async def test_a_connection_dropping_mid_lines_is_a_transport_error() -> None:
    """Map a network failure while lines arrive to ``TransportError``, as for bytes."""
    body = _Body(b"first\n", then=httpx2.ReadError("connection dropped"))
    with pytest.raises(TransportError):
        async with _client(_streaming(body)).stream("f") as stream:
            _ = [line async for line in stream.aiter_lines()]


async def test_an_event_stream_with_parameters_is_an_event_stream() -> None:
    """Read events from a ``text/event-stream`` that names a charset."""
    handler = _answer(
        httpx2.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, content=b"data: a\n\n")
    )
    async with _client(handler).stream("events") as stream:
        assert [event.data async for event in stream.aiter_events()] == ["a"]


async def test_a_stream_without_a_content_type_is_named_as_such() -> None:
    """Say ``'none'`` when a stream read as events declares no content type."""
    async with _client(_answer(httpx2.Response(200, content=b"data: a\n\n"))).stream("events") as stream:
        with pytest.raises(ResponseParseError, match=r"got content type 'none'$"):
            stream.aiter_events()


async def test_an_unended_line_past_the_size_limit_is_refused() -> None:
    """Refuse a line past ``max_event_size`` before it ends, so a body with no newline cannot grow without bound."""
    handler = _answer(httpx2.Response(200, headers=_SSE, content=b"data: " + b"x" * 64))
    with pytest.raises(ResponseTooLargeError, match="server-sent event over 16 bytes"):
        await _drain_events(_client(handler), max_event_size=16)


async def test_an_event_past_the_size_limit_names_the_limit_and_the_call() -> None:
    """Refuse an event past ``max_event_size``, naming the limit and the call."""
    headers = {**_SSE, "x-request-id": "req-7"}
    handler = _answer(httpx2.Response(200, headers=headers, content=b"data: " + b"x" * 64 + b"\n\n"))
    with pytest.raises(ResponseTooLargeError) as raised:
        await _drain_events(_client(handler), max_event_size=16)

    error = raised.value
    assert str(error) == "[x.test] server-sent event over 16 bytes from GET events"
    assert (error.method, error.url, error.request_id) == ("GET", "events", "req-7")


# Lines: split as httpx2 splits them, bounded, and decoded without a raw error.

#: Every line ending ``str.splitlines`` knows, a CRLF and a multi-byte character among them, and an unended last line.
_LINES = "a\r\nb\rc\nd\x0be\x0cf\x1cg\x1dh\x1ei\x85j\u2028k\u2029l\r\rm\n\nnü".encode()


async def _lines(*chunks: bytes, max_line_size: int | None = 1000, charset: str | None = None) -> list[str]:
    """Return the lines a stream of *chunks* yields, with lines up to *max_line_size* characters."""
    headers = None if charset is None else {"content-type": f"text/plain; charset={charset}"}
    async with _client(_streaming(_Body(*chunks), headers)).stream("f") as stream:
        return [line async for line in stream.aiter_lines(max_line_size=max_line_size)]


async def _drain_lines(client: Client) -> None:
    """Read every line of ``f`` from *client*, with the default line limit."""
    async with client.stream("f") as stream:
        async for _ in stream.aiter_lines():
            pass


async def test_lines_split_as_httpx2_splits_them_however_the_body_is_cut() -> None:
    """Yield the lines httpx2 yields for a body with every line ending, however it is cut into two chunks."""
    expected = [line async for line in httpx2.Response(200, content=_LINES).aiter_lines()]
    for cut in range(len(_LINES) + 1):
        assert await _lines(_LINES[:cut], _LINES[cut:]) == expected, cut


@pytest.mark.parametrize(
    "chunks",
    [(b"x" * 20,), (b"x" * 10, b"x" * 10), (b"abc\n" + b"x" * 17 + b"\n",)],
    ids=["unended", "unended-across-chunks", "ended"],
)
async def test_a_line_past_the_size_limit_is_refused(chunks: tuple[bytes, ...]) -> None:
    """Refuse a line past ``max_line_size``, before it ends or once it has, naming the limit and the call."""
    with pytest.raises(ResponseTooLargeError, match=r"^\[x.test\] line over 16 characters from GET f"):
        await _lines(*chunks, max_line_size=16)


async def test_lines_of_exactly_the_size_limit_are_read() -> None:
    """Read lines of exactly ``max_line_size`` characters, one held across chunks and a CR waiting for its LF."""
    assert await _lines(b"abcd", b"\r", b"\nefgh\r", max_line_size=4) == ["abcd", "efgh"]


async def test_lines_are_bounded_by_default() -> None:
    """Refuse a line that never ends once it passes the default limit of 1 MiB."""
    body = _Body(*(b"x" * 65536 for _ in range(DEFAULT_MAX_EVENT_SIZE // 65536 + 1)))
    with pytest.raises(ResponseTooLargeError, match=f"line over {DEFAULT_MAX_EVENT_SIZE} characters"):
        await _drain_lines(_client(_streaming(body)))


async def test_lines_may_be_unbounded() -> None:
    """Read a line of any length with ``max_line_size=None``."""
    assert await _lines(b"x" * 5000, b"\n", max_line_size=None) == ["x" * 5000]


@pytest.mark.parametrize("charset", ["base64", "rot13", "idna", "undefined"])
async def test_lines_under_a_charset_that_decodes_no_text_are_utf_8(charset: str) -> None:
    """Read lines as UTF-8 under a ``charset`` that is no text encoding, as no ``charset`` is."""
    assert await _lines("café\n".encode(), charset=charset) == ["café"]


async def test_a_body_its_charset_cannot_decode_is_unreadable() -> None:
    """Raise ``ResponseParseError`` for a UTF-16 body without a byte order mark, which UTF-16 refuses."""
    with pytest.raises(ResponseParseError, match=r"^\[x.test\] unreadable 200 body for GET f: 'utf-16' codec"):
        await _lines(b"h\x00i\x00\n\x00", charset="utf-16")
