# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``FakeTransport``: a route table of canned replies under a real client, with a log of every request."""

from __future__ import annotations

import dataclasses
import gzip
import re
from typing import TYPE_CHECKING, Any, Final, cast

import httpx2
import pytest

from headgate import (
    CallPolicy,
    Client,
    Form,
    HttpOptions,
    Rate,
    RateBudget,
    Reader,
    TransportError,
    UpstreamStatusError,
    as_bytes,
    nothing,
)
from headgate.testing import FakeTransport, Respond, UnmatchedRequestError
from tests.support.responses import RESPONSE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from headgate.testing import Reply

_BASE = "https://api.example.test/v1"
_RATE = Rate.per_second(1000)


def _client(fake: FakeTransport, *, policy: CallPolicy | None = None) -> Client:
    """Build a client over *fake*."""
    return Client(
        base_url=_BASE, policy=dataclasses.replace(policy or CallPolicy(), rate=_RATE), http=HttpOptions(transport=fake)
    )


async def test_a_route_serves_its_replies_in_order_and_repeats_the_last() -> None:
    """Serve a retry sequence from one route, then keep serving its last reply."""
    fake = FakeTransport().reply("GET", "/v1/series", 503, httpx2.Response(200, content=b"ok"))
    client = _client(fake)

    assert await client.get("series", expect=as_bytes) == b"ok"
    assert await client.get("series", expect=as_bytes) == b"ok"
    assert [request.url.path for request in fake.calls] == ["/v1/series"] * len(("503", "200", "200"))


async def test_a_route_serves_a_respond_step_as_faulty_transport_does() -> None:
    """Answer with a ``Respond``: its status, its ``Retry-After``, and its JSON body with a JSON content type."""
    fake = FakeTransport().reply("GET", "/v1/series", Respond(503, retry_after=2.0), Respond(json={"id": "GDP"}))
    client = _client(fake, policy=CallPolicy(retry=None))

    with pytest.raises(UpstreamStatusError) as raised:
        await client.get("series", expect=nothing)
    reply = await client.get("series", expect=RESPONSE)

    assert (raised.value.status_code, raised.value.retry_after) == (503, 2.0)
    assert (reply.headers["content-type"], reply.json()) == ("application/json", {"id": "GDP"})


async def test_a_route_without_replies_answers_an_empty_200() -> None:
    """Answer with an empty 200 when a route was given no reply."""
    fake = FakeTransport().reply("delete", "/v1/orders/1")
    await _client(fake).delete("orders/1", expect=nothing)
    assert len(fake.calls_to("DELETE", "/v1/orders/1")) == 1


async def test_a_reply_function_sees_the_request_and_may_be_async() -> None:
    """Answer through a sync or an async function of the request, which sees its body."""

    def echo(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=request.content)

    async def shout(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=request.content.upper())

    fake = FakeTransport().reply("POST", "/v1/echo", echo).reply("POST", "/v1/shout", shout)
    client = _client(fake)

    assert await client.post("echo", expect=as_bytes, body=Form({"a": "b"})) == b"a=b"
    assert await client.post("shout", expect=as_bytes, body=Form({"a": "b"})) == b"A=B"


async def test_a_reply_function_can_fail_the_network() -> None:
    """Raise what the reply function raises, which the client maps like any network failure."""

    def refuse(request: httpx2.Request) -> httpx2.Response:
        msg = "connection refused"
        raise httpx2.ConnectError(msg, request=request)

    fake = FakeTransport().reply("GET", "/v1/x", refuse)
    with pytest.raises(TransportError):
        await _client(fake, policy=CallPolicy(retry=None)).get("x", expect=nothing)


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout])
async def test_a_reply_that_fails_to_connect_failed_before_the_body_was_written(
    error: type[httpx2.TransportError],
) -> None:
    """Re-send a POST with a body after its reply function fails to connect, as after ``ConnectFail``: nothing was sent.

    The fake read the body for its log before the function ran, through the layer that counts what is written, so
    the failure read as one after the body was sent, and the POST was not retried.
    """
    answers = iter([error, None])

    def flaky(request: httpx2.Request) -> httpx2.Response:
        if (failure := next(answers)) is not None:
            msg = "connection refused"
            raise failure(msg, request=request)
        return httpx2.Response(201, content=request.content)

    fake = FakeTransport().reply("POST", "/v1/orders", flaky)

    assert await _client(fake).post("orders", expect=as_bytes, body=Form({"qty": "1"})) == b"qty=1"
    assert [call.content for call in fake.calls] == [b"qty=1", b"qty=1"]


async def test_a_reply_that_fails_after_connecting_may_have_been_processed() -> None:
    """Leave a POST unretried when its reply function fails as only a send that went out can: it may have been read."""

    def reset(request: httpx2.Request) -> httpx2.Response:
        msg = "connection reset"
        raise httpx2.ReadError(msg, request=request)

    fake = FakeTransport().reply("POST", "/v1/orders", reset)

    with pytest.raises(TransportError):
        await _client(fake).post("orders", expect=nothing, body=Form({"qty": "1"}))
    assert len(fake.calls) == 1


async def _answers_nothing(request: httpx2.Request) -> None:
    """Forget to return the response, as an async reply function may."""
    del request


async def _answers_a_body(request: httpx2.Request) -> dict[str, int]:
    """Return the body, not a response of it, as an async reply function may."""
    del request
    return {"ok": 1}


@pytest.mark.parametrize(
    ("route", "name"),
    [("/v1/x", "GET /v1/x"), (f"{_BASE}/x", f"GET {_BASE}/x")],
    ids=["path", "absolute-url"],
)
@pytest.mark.parametrize(
    ("reply", "got"),
    [
        (lambda _request: None, "NoneType"),
        (lambda _request: {"ok": 1}, "dict"),
        (lambda _request: Respond, "the class Respond"),
        (lambda _request: Respond(json={"ok": 1}), "Respond"),
        (_answers_nothing, "NoneType"),
        (_answers_a_body, "dict"),
    ],
    ids=["none", "body", "respond-class", "respond", "async-none", "async-body"],
)
async def test_a_reply_function_returning_no_response_fails_the_call_naming_its_route(
    route: str, name: str, reply: object, got: str
) -> None:
    """Raise ``TypeError`` naming the route and what its function returned, sync or async, and send nothing again.

    A sync function's ``None`` or dict failed as ``'NoneType' object can't be awaited``, naming no route.
    """
    fake = FakeTransport().reply("GET", route, cast("Any", reply))
    message = (
        rf"^the reply function for {re.escape(name)} returned {got}, not an httpx2\.Response: return one, or give "
        r"the route a Respond or a status instead$"
    )
    with pytest.raises(TypeError, match=message):
        await _client(fake).get("x", expect=nothing)
    assert len(fake.calls) == 1


async def test_a_compressed_reply_is_served_again_and_again() -> None:
    """Copy a response per request, so an encoded body decodes every time."""
    compressed = httpx2.Response(200, content=gzip.compress(b"hello"), headers={"content-encoding": "gzip"})
    fake = FakeTransport().reply("GET", "/v1/file", compressed)
    client = _client(fake)
    assert await client.get("file", expect=as_bytes) == b"hello"
    assert await client.get("file", expect=as_bytes) == b"hello"


async def test_an_unmatched_request_fails_the_test_rather_than_the_call() -> None:
    """Raise ``UnmatchedRequestError`` naming the request (credentials redacted) and the routes, unretried."""
    fake = FakeTransport().reply("GET", "/v1/known")
    with pytest.raises(UnmatchedRequestError) as caught:
        await _client(fake).get("unknown", expect=nothing, params={"api_key": "s3cret"})

    message = str(caught.value)
    assert "GET https://api.example.test/v1/unknown?api_key=" in message
    assert "s3cret" not in message
    assert "routes: GET /v1/known" in message
    assert len(fake.calls) == 1


async def test_an_empty_table_says_it_has_no_routes() -> None:
    """Name the absence of routes when there are none."""
    with pytest.raises(UnmatchedRequestError, match=r"routes: none"):
        await _client(FakeTransport()).get("x", expect=nothing)


async def test_a_status_reply_reaches_the_status_ladder() -> None:
    """Serve a bare status as an empty response with it."""
    fake = FakeTransport().reply("GET", "/v1/missing", httpx2.codes.NOT_FOUND)
    with pytest.raises(UpstreamStatusError) as caught:
        await _client(fake).get("missing", expect=nothing)
    assert caught.value.status_code == httpx2.codes.NOT_FOUND


@pytest.mark.parametrize("status", [99, 100, 101, 103, 600])
def test_a_status_no_answer_has_is_refused_where_it_is_written(status: int) -> None:
    """Refuse a bare status, and a ``Respond``'s, outside 200-599, which the fakes answered with as if it were one.

    A 1xx was taken, and handed back as the answer, where httpx2 reads past an interim one to the answer after it.
    """
    with pytest.raises(ValueError, match=rf"^reply\(\*replies\) takes a final status, 200 to 599 \(got {status}\)"):
        FakeTransport().reply("GET", "/v1/x", status)
    with pytest.raises(ValueError, match=rf"^status_code= takes a final status, 200 to 599 \(got {status}\)"):
        Respond(status)


@pytest.mark.parametrize(
    ("step", "content_type"),
    [(Respond(json={"id": 7}), "application/json"), (Respond(content=b"id,price\n", headers={"X-Id": "7"}), None)],
    ids=["json", "content"],
)
async def test_a_head_is_answered_with_the_head_of_its_respond_alone(step: Respond, content_type: str | None) -> None:
    """Answer a HEAD with a ``Respond``'s status and headers and no body, as the network does.

    The body was served, so a HEAD read the body a GET would get.
    """
    fake = FakeTransport().reply("HEAD", "/v1/series", step)

    response = await _client(fake).head("series", expect=RESPONSE)

    assert (response.status_code, response.headers.get("Content-Type"), response.content) == (200, content_type, b"")


async def test_a_head_is_answered_with_the_head_of_a_copied_response_alone() -> None:
    """Answer a HEAD with a copied ``httpx2.Response``'s status and headers and no body, as a ``Respond`` answers one.

    The copied body was served, so a HEAD read the body a GET would get.
    """
    fake = FakeTransport().reply("HEAD", "/v1/series", httpx2.Response(200, json={"id": 7}))

    response = await _client(fake).head("series", expect=RESPONSE)

    assert (response.status_code, response.headers["Content-Type"], response.content) == (200, "application/json", b"")


@pytest.mark.parametrize("status", [204, 304])
def test_a_copied_response_with_no_body_status_and_a_body_is_refused_where_the_route_is_written(status: int) -> None:
    """Refuse an ``httpx2.Response`` built with a body beside a 204 or a 304, as ``Respond`` refuses one.

    The fake served the body, where the network sends none.
    """
    message = (
        rf"^reply\(\*replies\) takes an httpx2.Response\({status}\) with no content=, json= or text=: a {status} has "
        rf"no body \(RFC 9110\), so the network sends none$"
    )
    with pytest.raises(ValueError, match=message):
        FakeTransport().reply("GET", "/v1/series", httpx2.Response(status, content=b"body"))


async def test_a_copied_no_body_response_over_a_stream_is_refused_where_it_is_served() -> None:
    """Refuse a 204 whose body, a stream no route can read, holds bytes, when it is served; serve an empty one.

    The body of a response built over ``stream=`` is not read where the route is written, so it is told where served.
    """
    fake = (
        FakeTransport()
        .reply("GET", "/v1/full", httpx2.Response(204, stream=httpx2.ByteStream(b"body")))
        .reply("GET", "/v1/empty", httpx2.Response(204, stream=httpx2.ByteStream(b"")))
    )
    client = _client(fake)

    message = (
        r"^the reply for GET /v1/full is an httpx2.Response\(204\) whose stream holds a body: a 204 has no body "
        r"\(RFC 9110\), so the network sends none$"
    )
    with pytest.raises(ValueError, match=message):
        await client.get("full", expect=RESPONSE)
    response = await client.get("empty", expect=RESPONSE)

    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize(
    ("reply", "body"), [(Respond(content=b"a,b\n"), b"a,b\n"), (200, b"")], ids=["respond", "status"]
)
async def test_a_respond_or_status_reply_streams_as_the_network_does(reply: Reply, body: bytes) -> None:
    """Serve a ``Respond`` or a bare status as a body still to arrive: read once, and only before its block ends.

    Both arrived already read, so a second read gave the body again, and so did a read after the block, where the
    network raises ``StreamConsumed`` and ``StreamClosed``.
    """
    client = _client(FakeTransport().reply("GET", "/v1/export.csv", reply))

    async with client.stream("export.csv") as stream:
        first = b"".join([chunk async for chunk in stream.aiter_bytes()])
        with pytest.raises(httpx2.StreamConsumed):
            await anext(stream.aiter_bytes())
    async with client.stream("export.csv") as unread:
        pass
    with pytest.raises(httpx2.StreamClosed):
        await anext(unread.aiter_bytes())

    assert first == body


async def test_an_open_stream_over_a_respond_reply_holds_its_slot() -> None:
    """Hold the ``max_in_flight`` slot of a stream over a ``Respond`` until the stream closes, as the network does.

    The reply arrived already read, so the slot came back as the block was entered, and a call the open stream keeps
    waiting on the network went through in the test.
    """
    budget = RateBudget(_RATE, max_in_flight=1)
    feed = Respond(headers={"Content-Type": "text/event-stream"}, content=b"data: x\n\n")
    fake = FakeTransport().reply("GET", "/v1/feed", feed)
    client = Client(base_url=_BASE, policy=CallPolicy(rate=budget), http=HttpOptions(transport=fake))

    async with client.events("feed"):
        assert budget.in_flight == 1
    assert budget.in_flight == 0


async def test_closing_the_client_closes_the_transport() -> None:
    """Record that the client closed it."""
    fake = FakeTransport()
    async with _client(fake):
        assert fake.closed is False
    assert fake.closed is True


def test_whether_the_transport_was_closed_is_read_only() -> None:
    """Refuse an assignment to ``closed``, which only a client's ``aclose()`` sets, as ``calls`` refuses one.

    ``fake.closed = "yes"`` was taken, so a test could read back what it wrote rather than what the client did.
    """
    fake = FakeTransport()

    with pytest.raises(AttributeError):
        cast("Any", fake).closed = "yes"
    assert fake.closed is False


async def test_each_send_is_logged_as_it_was_sent() -> None:
    """Log a snapshot of every send, so a request changed between attempts shows each attempt's own headers."""
    fake = FakeTransport().reply("GET", "/x")
    request = httpx2.Request("GET", "https://api.example.test/x", headers={"X-Attempt": "1"})
    await fake.handle_async_request(request)
    request.headers["X-Attempt"] = "2"
    await fake.handle_async_request(request)

    assert [call.headers["X-Attempt"] for call in fake.calls] == ["1", "2"]
    assert fake.calls[0] is not request


async def test_each_send_reads_the_body_stream_again() -> None:
    """Read the body from the request's stream on every send, so a one-shot stream sent twice fails as on the wire."""

    async def body() -> AsyncIterator[bytes]:
        yield b"a"
        yield b"b"

    fake = FakeTransport().reply("POST", "/x")
    request = httpx2.Request("POST", "https://api.example.test/x", content=body())
    await fake.handle_async_request(request)

    with pytest.raises(httpx2.StreamConsumed):
        await fake.handle_async_request(request)
    assert [call.content for call in fake.calls] == [b"ab"]


async def test_the_log_keeps_the_headers_as_sent_for_a_streamed_body() -> None:
    """Log a streamed body's headers as they went out, without a ``Content-Length`` the send never had."""

    async def body() -> AsyncIterator[bytes]:
        yield b"ab"

    fake = FakeTransport().reply("POST", "/x")
    await fake.handle_async_request(httpx2.Request("POST", "https://api.example.test/x", content=body()))

    (call,) = fake.calls
    assert (call.headers.get("transfer-encoding"), call.headers.get("content-length")) == ("chunked", None)


#: Reads the status a call was answered with.
_STATUS: Final = Reader(lambda response: response.status_code)


async def test_a_route_written_as_an_absolute_url_matches_its_origin_too() -> None:
    """Match a route given as an absolute URL on its origin and path, so a request to another host matches nothing.

    A path-only route still matches any host, and an absolute URL is matched before it: a token host and the API host
    each answer their own.
    """
    fake = (
        FakeTransport()
        .reply("POST", "https://AUTH.example.test:443/oauth/token", 201)
        .reply("POST", "/oauth/token", 202)
    )
    client = _client(fake)

    token = await client.post(httpx2.URL("https://auth.example.test/oauth/token"), expect=_STATUS)
    api = await client.post(httpx2.URL("https://api.example.test/oauth/token"), expect=_STATUS)
    pinned = FakeTransport().reply("POST", "https://auth.example.test/oauth/token")
    with pytest.raises(UnmatchedRequestError, match=r"\(routes: POST https://auth\.example\.test/oauth/token\)$"):
        await _client(pinned).post(httpx2.URL("https://evil.example.test/oauth/token"), expect=nothing)

    assert (token, api) == (201, 202)
    assert len(fake.calls_to("POST", "https://auth.example.test/oauth/token")) == 1
    assert len(fake.calls_to("POST", "/oauth/token")) == len(("auth", "api"))


@pytest.mark.parametrize(
    ("path", "fix"),
    [
        ("/v2/tasks?page=2", "write '/v2/tasks'"),
        ("/v2/tasks#top", "write '/v2/tasks'"),
        ("https://auth.example.test/token?grant=x", "write 'https://auth.example.test/token'"),
        ("v2/tasks", "start a path with '/', the client's base path included, or give an absolute URL its scheme"),
        ("auth.example.test/token", "start a path with '/'"),
        ("http://[::1", "it is not a URL httpx2 can read (Invalid port: ':1')"),
        ("ftp://files.example.test/x", "a client sends only http and https URLs"),
    ],
    ids=["query", "fragment", "url-query", "relative", "no-scheme", "malformed", "scheme"],
)
def test_a_route_that_could_never_match_is_refused_where_it_is_written(path: str, fix: str) -> None:
    """Refuse a route or a ``calls_to`` with a query, a fragment or a relative path, saying how to write it."""
    message = (
        rf"^path= takes a path as sent, such as '/v1/items', or an absolute URL, .* \(got {re.escape(repr(path))}\)"
    )
    with pytest.raises(ValueError, match=rf"{message}: .*{re.escape(fix)}"):
        FakeTransport().reply("GET", path, 200)
    with pytest.raises(ValueError, match=rf"{message}: .*{re.escape(fix)}"):
        FakeTransport().calls_to("GET", path)


async def test_a_method_is_matched_in_any_case_of_ascii_letters() -> None:
    """Match a route's method, and a ``calls_to``'s, in any case, as a request upper-cases its own."""
    fake = FakeTransport().reply("post", "/v1/orders", 201)

    await _client(fake).post("orders", expect=nothing)

    assert [request.method for request in fake.calls_to("Post", "/v1/orders")] == ["POST"]


@pytest.mark.parametrize("method", ["po\u017ft", "\u0131tems", "G\u00c9T"], ids=["long-s", "dotless-i", "accented"])
def test_a_method_with_a_letter_outside_ascii_is_refused(method: str) -> None:
    """Refuse a method with a letter outside ASCII, which no request carries, in a route and in ``calls_to`` alike.

    ``str.upper()`` made ``POST`` of a ``post`` spelt with U+017F, so the route answered every POST, where
    ``stream(method=)`` and ``RetryPolicy(methods=)`` refuse such a method.
    """
    message = rf"^method= takes an HTTP method, a str such as 'GET' \(got {re.escape(repr(method))}\): write it in "
    with pytest.raises(ValueError, match=message):
        FakeTransport().reply(method, "/v1/orders", 201)
    with pytest.raises(ValueError, match=message):
        FakeTransport().calls_to(method, "/v1/orders")


@pytest.mark.parametrize(
    "route", ["/v1/a b/na\u00efve", "https://api.example.test/v1/a b/na\u00efve"], ids=["path", "url"]
)
async def test_a_route_is_escaped_as_a_url_is(route: str) -> None:
    """Escape a space and a non-ASCII character in a route as a URL's path is, so either form matches what is sent."""
    fake = FakeTransport().reply("GET", route, 204)

    await _client(fake).get(t"{'a b'}/{'na\u00efve'}", expect=nothing)

    assert len(fake.calls_to("GET", route)) == 1


@pytest.mark.parametrize("reply", [Respond, httpx2.Response], ids=["respond", "response"])
def test_a_class_given_as_a_reply_is_refused_where_it_is_written(reply: type) -> None:
    """Refuse a class as a reply, which the route would call with the request and get no response from."""
    message = rf"^reply\(\*replies\) takes a Respond, .* \(got the class {reply.__name__}\)$"
    with pytest.raises(TypeError, match=message):
        FakeTransport().reply("GET", "/x", cast("Any", reply))
