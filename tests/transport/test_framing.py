# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A body its ``Content-Length`` misstates fails as headgate's ``TransportError``, whoever misstated it.

A middleware that rewrote the body, a call that set a wrong length, or a hook that framed a streamed upload it wrapped
by a wrong one sent a request whose body and length disagree. The default transport refused it with h11's own
``LocalProtocolError``, outside headgate's errors, and a server reading the declared length of one sent as given would
take the rest as the start of the next request on the connection. The client counts each body as it is sent, and
refuses one that runs past its length or ends short of it, on every transport.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, cast, override

import httpx2
import pytest

from headgate import CachedTokenAuth, Client, HttpOptions, Minted, Raw, TransportError, nothing
from headgate.testing import FakeTransport
from tests.security._servers import serving
from tests.support.body_auths import Prefixed

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from headgate import Auth, Middleware, Next

#: The call's own body.
_FORM = b"asset=XBT"

#: What the call's error says: the request was refused, and why, in lengths rather than any header's value.
_REFUSAL = (
    r"could not be encoded \(LocalProtocolError\): its body (runs past|ends at \d+ bytes, short of) its Content-Length"
)


class _Misframes:
    """A middleware that puts a prefix in front of the body and leaves its ``Content-Length`` as it was."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Prefix the body, then pass the request on."""
        request.stream = httpx2.ByteStream(b"prefix=1&" + request.content)
        return await call_next(request)


class _WrapsUpload(CachedTokenAuth):
    """A token auth that wraps a streamed upload with the token and frames it by a length of its own."""

    credential_params: ClassVar = frozenset({"access_token"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield Minted("tok", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        stream = request.stream
        assert isinstance(stream, httpx2.AsyncByteStream)
        request.stream = Prefixed(b"access_token=%s&" % token.encode(), stream)
        request.headers["Content-Length"] = "1"


async def _upload() -> AsyncIterator[bytes]:
    """Stream the call's own body, once."""
    yield _FORM


#: Who misstates the length: the client's auth and middleware, and the call's own headers and body.
_CASES: list[tuple[type[Auth] | None, tuple[Middleware, ...], dict[str, str], bool]] = [
    (None, (_Misframes(),), {}, False),
    (None, (), {"Content-Length": "5"}, False),
    (None, (), {"Content-Length": "20"}, False),
    (None, (), {"Content-Length": "5, 5"}, False),
    (_WrapsUpload, (), {"Content-Length": str(len(_FORM))}, True),
]
_IDS = [
    "middleware-runs-past-it",
    "call-runs-past-it",
    "call-ends-short-of-it",
    "call-runs-past-a-length-given-twice",
    "hook-on-an-upload",
]


@pytest.mark.parametrize(("auth", "middleware", "headers", "streamed"), _CASES, ids=_IDS)
async def test_a_body_its_length_misstates_fails_over_the_default_transport(
    auth: type[Auth] | None, middleware: tuple[Middleware, ...], headers: dict[str, str], *, streamed: bool
) -> None:
    """Raise ``TransportError`` before the server has the request, where h11 raised its own error."""
    async with serving() as server:
        built = Client(base_url=server.url("/v1"), auth=None if auth is None else auth(), middleware=middleware)
        async with built:
            with pytest.raises(TransportError, match=_REFUSAL):
                await built.post("x", body=Raw(_upload() if streamed else _FORM), headers=headers, expect=nothing)

    assert server.requests == []


@pytest.mark.parametrize(("auth", "middleware", "headers", "streamed"), _CASES, ids=_IDS)
async def test_a_body_its_length_misstates_fails_over_any_transport(
    auth: type[Auth] | None, middleware: tuple[Middleware, ...], headers: dict[str, str], *, streamed: bool
) -> None:
    """Raise ``TransportError`` over a transport that checks nothing, such as the fake network, too."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)
    built = Client(
        base_url="https://api.example.test/v1",
        auth=None if auth is None else auth(),
        middleware=middleware,
        http=HttpOptions(transport=fake),
    )

    with pytest.raises(TransportError, match=_REFUSAL):
        await built.post("x", body=Raw(_upload() if streamed else _FORM), headers=headers, expect=nothing)
    assert fake.calls == ()


class _Takes(httpx2.AsyncBaseTransport):
    """A network that records each chunk of the body it takes."""

    def __init__(self) -> None:
        """Record nothing yet."""
        self.taken: list[bytes] = []

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        async for chunk in cast("httpx2.AsyncByteStream", request.stream):
            self.taken.append(chunk)
        return httpx2.Response(200, request=request)


@pytest.mark.parametrize(
    "chunks", [[b"amount=10", b"0"], [b"amount=10", b"", b"0"]], ids=["next", "after-an-empty-one"]
)
async def test_an_upload_that_runs_past_its_length_in_a_later_chunk_sends_none_of_it(chunks: list[bytes]) -> None:
    """Refuse an upload its first chunk fills to the stated length and a later one runs past, before any of it is sent.

    A server that has the length it was told takes the request as it was cut short, and acts on it.
    """

    async def upload() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    network = _Takes()
    built = Client(base_url="https://api.example.test/v1", http=HttpOptions(transport=network))

    with pytest.raises(TransportError, match=_REFUSAL):
        await built.post("orders", body=Raw(upload()), headers={"Content-Length": "9"}, expect=nothing)
    assert network.taken == []
