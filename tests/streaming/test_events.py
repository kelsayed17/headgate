# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``Client.events``: a server-sent event stream, opened with ``Accept: text/event-stream`` and no read limit.

It is :meth:`~headgate.Client.stream` with two defaults, so the ``Stream`` it opens is the one ``stream()`` opens, and
the caller's own ``headers=`` and ``timeout=`` win over either default.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest

from headgate import CallPolicy, Client, HttpOptions, Timeouts, TransportError
from headgate.testing import DropMidResponse, FakeTransport, FaultyTransport, Respond, TestClock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from headgate.streaming import EventOptions

#: One event, as a server sends it.
_EVENT = b"id: 7\nevent: tick\ndata: hi\n\n"

#: The head of an event stream.
_SSE = {"Content-Type": "text/event-stream"}


class _Recording:
    """Answer every request with *body*, :data:`_EVENT` by default, recording what it asked for and its read timeout."""

    def __init__(self, body: bytes = _EVENT) -> None:
        """Answer with *body*, recording nothing yet."""
        self._body = body
        self.accepts: list[str | None] = []
        self.reads: list[object] = []
        self.last_event_ids: list[str | None] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        """Record *request* and answer it."""
        self.accepts.append(request.headers.get("accept"))
        self.reads.append(request.extensions["timeout"]["read"])
        self.last_event_ids.append(request.headers.get("last-event-id"))
        return httpx2.Response(200, headers=_SSE, content=self._body, request=request)


def _client(recording: _Recording) -> Client:
    """Return a client over *recording*, with no deadline to cut the timeouts it sees."""
    return Client(
        base_url="https://api.example.test",
        policy=CallPolicy(deadline=None),
        http=HttpOptions(transport=httpx2.MockTransport(recording)),
    )


async def test_events_asks_for_an_event_stream_with_no_read_limit() -> None:
    """Send a GET with ``Accept: text/event-stream`` and no read timeout, and read its events from the stream."""
    recording = _Recording()
    async with _client(recording).events("feed") as stream:
        events = [event async for event in stream.aiter_events()]

    assert [(event.id, event.event, event.data) for event in events] == [("7", "tick", "hi")]
    assert (recording.accepts, recording.reads) == (["text/event-stream"], [None])


@pytest.mark.parametrize(
    ("options", "accept", "read"),
    [
        ({"headers": {"accept": "text/event-stream; charset=utf-8"}}, "text/event-stream; charset=utf-8", None),
        ({"timeout": Timeouts(read=10.0)}, "text/event-stream", 10.0),
        ({"timeout": Timeouts(connect=1.0)}, "text/event-stream", None),
    ],
    ids=["own-accept", "own-read", "other-phase"],
)
async def test_the_callers_accept_and_read_timeout_win(options: EventOptions, accept: str, read: float | None) -> None:
    """Keep the caller's own ``Accept`` and read timeout over the defaults; a timeout without ``read`` sets none."""
    recording = _Recording()
    async with _client(recording).events("feed", **options):
        pass

    assert (recording.accepts, recording.reads) == ([accept], [read])


async def test_events_resumes_after_the_last_event_id() -> None:
    """Send ``Last-Event-ID``, as ``stream()`` does, to resume after the last event a previous stream saw."""
    recording = _Recording()
    async with _client(recording).events("feed", last_event_id="7"):
        pass

    assert recording.last_event_ids == ["7"]


def test_a_timeout_of_the_wrong_kind_is_refused_as_any_calls() -> None:
    """Refuse a ``timeout=`` that is not a ``Timeouts`` with the message any call gives, before anything is sent."""
    recording = _Recording()

    with pytest.raises(TypeError, match=r"^timeout= takes a Timeouts"):
        _client(recording).events("feed", timeout=cast("Any", 5.0))

    assert recording.reads == []


@pytest.mark.parametrize("opened", ["41", "", None], ids=["an-id", "reset", "none"])
async def test_a_resumed_stream_reads_the_id_it_resumed_after_until_the_server_sends_one(opened: str | None) -> None:
    """Start ``last_event_id`` at the ``last_event_id=`` a stream was opened with, as a browser's ``EventSource`` does.

    So an event read before the server sends an id carries that one, as an event after one with an id carries its, and
    a stream that drops before a new id still says where to resume; the server's next id replaces it.
    """
    async with _client(_Recording(b"data: a\n\nid: 42\ndata: b\n\n")).events("feed", last_event_id=opened) as stream:
        before = stream.last_event_id
        seen = [(event.data, event.id, stream.last_event_id) async for event in stream.aiter_events()]

    assert before == opened
    assert seen == [("a", opened or "", opened), ("b", "42", "42")]


async def _follow_feed(
    client: Client, handle: Callable[[str, str], object], sleep: Callable[[float], Awaitable[None]]
) -> None:
    """Read ``feed`` into *handle* as the streaming guide's ``follow_feed`` does, until the server says stop.

    It is the guide's loop as written, but for taking its client, its handler and its sleep: it re-opens the stream
    whenever it ends, dropped or not, after the last event read, waiting the server's last ``retry:`` first.
    """
    resume_from, wait = None, 3.0
    while True:
        async with client.events("feed", last_event_id=resume_from) as stream:
            with contextlib.suppress(TransportError):  # the connection dropped: resume after the last event read
                async for event in stream.aiter_events():
                    handle(event.event, event.data)
            resume_from = stream.last_event_id
            if stream.reconnect_after is not None:
                wait = stream.reconnect_after
        if stream.status_code == httpx2.codes.NO_CONTENT:
            return  # the server said stop
        await sleep(wait)


async def test_the_guides_resume_loop_resumes_across_a_drop_until_the_server_says_stop() -> None:
    """Resume after the last event read, across a drop and a stream that sends no id, until a 204 stops it.

    The first stream sets ``retry: 2500`` and id 41, then drops mid-body; the next sends an event with no id and ends;
    the third is a 204. Each reconnect sends ``Last-Event-ID: 41`` and first waits the 2.5 seconds the server set.
    """
    faults = FaultyTransport(
        schedule=[
            DropMidResponse(Respond(headers=_SSE, content=b"retry: 2500\nid: 41\ndata: a\n\n")),
            Respond(headers=_SSE, content=b"data: b\n\n"),
            Respond(204),
        ]
    )
    clock = TestClock()
    with clock.install():
        client = Client(base_url="https://api.example.test", http=HttpOptions(transport=faults))
    seen: list[tuple[str, str]] = []

    await _follow_feed(client, lambda event, data: seen.append((event, data)), clock.sleep)

    assert seen == [("message", "a"), ("message", "b")]
    assert [call.headers.get("last-event-id") for call in faults.calls] == [None, "41", "41"]
    assert clock.sleeps == [2.5, 2.5]


@pytest.mark.parametrize("headers", [{}, _SSE, {"Content-Type": "application/json"}], ids=["none", "sse", "json"])
async def test_a_204_is_a_stream_without_events(headers: dict[str, str]) -> None:
    """Read no events from a 204, whatever its ``Content-Type``: a server answers one to say there is nothing more.

    An ``EventSource`` stops reconnecting on it, and the block ends cleanly, so a resume loop stops on its status.
    """
    fake = FakeTransport().reply("GET", "/feed", Respond(204, headers=headers))
    client = Client(base_url="https://api.example.test", http=HttpOptions(transport=fake))

    async with client, client.events("feed", last_event_id="9") as stream:
        events = [event async for event in stream.aiter_events()]

    assert (stream.status_code, events, stream.last_event_id) == (httpx2.codes.NO_CONTENT, [], "9")
