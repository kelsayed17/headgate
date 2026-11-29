# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""An auth's one re-send on a 401: what it costs, and when the server's answer rules it out.

httpx2 reads in full every response an auth flow answers with another request, below the client's
``max_response_bytes`` cap, so an auth drops the 401's body before re-sending, as a followed redirect's is dropped. A
``CachedTokenAuth`` under a headgate client does not buffer the call's body for that re-send either: a body that can be
sent again (bytes, a factory) is re-sent, and a one-shot stream is not, so a large upload is never held in memory.

A 401 that answered a redirect which changed the call's method (a POST a 303 made a GET) is the call's result: the
server answered the call's request, so sending it again would repeat what it did, an order placed twice.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import Auth, AuthError, CachedTokenAuth, Client, HttpOptions, Json, Minted, Raw, SigningAuth
from headgate._responses import nothing
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

_BASE = "https://api.example"
#: The client's response cap in these tests, far below the 401 body.
_CAP = 1024
#: The 401 body's chunks, each one cap's worth.
_CHUNKS = 64


class _Signer(SigningAuth):
    """Signs with a fixed header."""

    credential_headers: ClassVar = frozenset({"X-Signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["X-Signature"] = "sig"


class _Minting(CachedTokenAuth):
    """Mints ``fresh`` whenever asked; tests seed it a stale token first."""

    def __init__(self) -> None:
        """Count the mints."""
        super().__init__()
        self.mints = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        yield Minted("fresh", 3600.0)


class _Counted(httpx2.AsyncByteStream):
    """A body of *chunks* chunks of one cap each, counting the chunks read from it."""

    def __init__(self, chunks: int) -> None:
        """Nothing read yet."""
        self.read = 0
        self._chunks = chunks

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self._chunks):
            self.read += 1
            yield b"x" * _CAP


class _Network(httpx2.AsyncBaseTransport):
    """Answers the first request 401 with a large body, and the rest *final* with a small one; records what it got."""

    def __init__(self, *, final: int = httpx2.codes.UNAUTHORIZED, large: bool = True) -> None:
        """Answer the re-send with *final*, and the first request with a large body unless *large* is false."""
        self.bodies: list[_Counted] = []
        self.sent: list[bytes] = []
        self.bearers: list[str | None] = []
        self.produced_before_send: list[int] = []
        self._final = final
        self._large = large

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.produced_before_send.append(len(_PRODUCED))
        self.sent.append(await request.aread())
        self.bearers.append(request.headers.get("Authorization"))
        status = httpx2.codes.UNAUTHORIZED if not self.bodies else self._final
        body = _Counted(_CHUNKS if self._large and not self.bodies else 0)
        self.bodies.append(body)
        return httpx2.Response(status, stream=body)


#: The chunks a test's one-shot upload has produced so far.
_PRODUCED: list[bytes] = []


@pytest.fixture(autouse=True)
def _nothing_produced() -> None:
    _PRODUCED.clear()


def _client(auth: Auth, network: httpx2.AsyncBaseTransport) -> Client:
    return Client(
        base_url=_BASE,
        auth=auth,
        http=HttpOptions(transport=network, max_response_bytes=_CAP),
    )


@pytest.mark.parametrize("auth", [_Signer, lambda: premint(_Minting(), "stale")], ids=["signing", "cached-token"])
async def test_the_401_an_auth_re_sends_after_is_not_read(auth: Callable[[], Auth]) -> None:
    """Drop the first 401's body unread before the re-send, instead of reading it in full past the cap."""
    network = _Network()
    async with _client(auth(), network) as client:
        with pytest.raises(AuthError):
            await client.get("orders", expect=nothing)

    assert network.bodies[0].read == 0


async def _upload() -> AsyncIterator[bytes]:
    for chunk in (b"part-1,", b"part-2"):
        _PRODUCED.append(chunk)
        yield chunk


async def test_a_token_auth_streams_a_one_shot_upload_and_does_not_re_send_it() -> None:
    """Send a one-shot stream as it is produced, and answer its 401 without a re-send, forgetting the stale token."""
    auth = premint(_Minting(), "stale")
    network = _Network(large=False)
    async with _client(auth, network) as client:
        with pytest.raises(AuthError):
            await client.post("orders", body=Raw(_upload()), expect=nothing)
        with pytest.raises(AuthError):
            await client.get("orders", expect=nothing)

    assert network.produced_before_send[0] == 0, "nothing was buffered before the send"
    assert network.sent[0] == b"part-1,part-2"
    assert network.bearers == ["Bearer stale", "Bearer fresh"], "no re-send; the next call minted in its place"


async def test_a_token_auth_re_sends_a_body_built_by_a_factory_in_full() -> None:
    """Re-send a factory's body after the re-mint, built afresh, since it can be sent again."""
    network = _Network(final=httpx2.codes.OK)
    async with _client(premint(_Minting(), "stale"), network) as client:
        await client.post("orders", body=Raw(_upload), expect=nothing)

    assert network.sent == [b"part-1,part-2", b"part-1,part-2"]


class _HoldsAnswers(_Network):
    """Answers 401, but only once *count* requests have arrived, so they are all sent before any answer is read."""

    def __init__(self, count: int) -> None:
        """Hold the answers until *count* requests arrived."""
        super().__init__(large=False)
        self._count = count
        self._arrived = asyncio.Event()

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(await request.aread())
        if len(self.sent) == self._count:
            self._arrived.set()
        await self._arrived.wait()
        return httpx2.Response(httpx2.codes.UNAUTHORIZED)


async def test_concurrent_one_shot_uploads_rejected_together_each_reach_the_caller() -> None:
    """Answer each one-shot upload's 401 as itself, the second finding the stale token already dropped."""
    auth = premint(_Minting(), "stale")
    network = _HoldsAnswers(2)
    async with _client(auth, network) as client:
        results = await asyncio.gather(
            *(client.post("orders", body=Raw(_upload()), expect=nothing) for _ in range(2)), return_exceptions=True
        )

    assert [type(result) for result in results] == [AuthError, AuthError]
    assert auth.mints == 0


#: The order a call places, answered with a redirect.
_ORDER = Json({"qty": 1})


#: What ``/orders/1`` answers in the redirect tests: a 401 challenging a digest, with a body of its own.
_CHALLENGED = {"WWW-Authenticate": 'Digest realm="api", nonce="abc", qop="auth"'}
_REJECTION = b'{"error": "expired"}'


def _redirected(status: int, sent: list[tuple[str, str, str | None]]) -> httpx2.MockTransport:
    """Answer ``/orders`` with a *status* redirect to ``/orders/1``, which answers 401; record each send.

    Each send is recorded as its method, its path and the bearer it carried.
    """

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.path, request.headers.get("Authorization")))
        if request.url.path == "/orders":
            return httpx2.Response(status, headers={"Location": f"{_BASE}/orders/1"})
        return httpx2.Response(httpx2.codes.UNAUTHORIZED, headers=_CHALLENGED, content=_REJECTION)

    return httpx2.MockTransport(answer)


class _Digest(Auth, httpx2.DigestAuth):
    """The auth guide's digest auth: httpx2's own flow, which answers a 401's challenge by sending the call again."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"user:pass"


@pytest.mark.parametrize(
    "auth",
    [_Signer, lambda: premint(_Minting(), "stale"), lambda: _Digest("user", "pass")],
    ids=["signing", "cached-token", "digest"],
)
@pytest.mark.parametrize(
    ("method", "status", "re_sent"),
    [
        pytest.param("POST", httpx2.codes.SEE_OTHER, False, id="post-303"),
        pytest.param("POST", httpx2.codes.FOUND, False, id="post-302"),
        pytest.param("POST", httpx2.codes.MOVED_PERMANENTLY, False, id="post-301"),
        pytest.param("PUT", httpx2.codes.SEE_OTHER, False, id="put-303"),
        pytest.param("POST", httpx2.codes.TEMPORARY_REDIRECT, True, id="post-307"),
        pytest.param("POST", httpx2.codes.PERMANENT_REDIRECT, True, id="post-308"),
        pytest.param("PUT", httpx2.codes.MOVED_PERMANENTLY, True, id="put-301"),
        pytest.param("GET", httpx2.codes.SEE_OTHER, True, id="get-303"),
        pytest.param("GET", httpx2.codes.FOUND, True, id="get-302"),
    ],
)
async def test_a_401_is_re_sent_only_to_a_redirect_that_kept_the_calls_method(
    auth: Callable[[], Auth], method: str, status: int, *, re_sent: bool
) -> None:
    """Re-send the call on a 401 its redirect got only when the redirect sent it on as it was, method and body.

    A 301, 302 or 303 that made a POST a GET left the server's answer to the POST behind it: the POST was re-sent after
    the GET's 401, so an order the server had processed was placed twice; any auth's flow that answers a 401 by
    sending the call again did it, the guide's digest auth among them. The 401 reaches the caller with its body.
    """
    sent: list[tuple[str, str, str | None]] = []
    options = {} if method == "GET" else {"body": _ORDER}
    async with _client(auth(), _redirected(status, sent)) as client:
        with pytest.raises(AuthError) as raised:
            await getattr(client, method.lower())("orders", expect=nothing, **options)

    assert [path for _, path, _ in sent].count("/orders") == (2 if re_sent else 1)
    assert _REJECTION.decode() in str(raised.value)


async def test_a_token_auth_forgets_the_stale_token_a_401_it_cannot_re_send_rejected() -> None:
    """Answer the 401 a 303's GET got without a re-send, forgetting the stale token, so the next call mints."""
    auth = premint(_Minting(), "stale")
    sent: list[tuple[str, str, str | None]] = []
    async with _client(auth, _redirected(httpx2.codes.SEE_OTHER, sent)) as client:
        for _ in range(2):
            with pytest.raises(AuthError):
                await client.post("orders", body=_ORDER, expect=nothing)

    assert [bearer for *_, bearer in sent] == ["Bearer stale"] * 2 + ["Bearer fresh"] * 2
    assert auth.mints == 1, "the fresh token's own 401 is a permissions problem: no second mint"


class _Bearer(Auth):
    """An auth of one's own that sends a stale bearer first, then does what *after* says on the call's response."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"bearer"


class _ResendsTheRefused(_Bearer):
    """On a 401, re-authenticates the request the 401 refused (the GET a 303 made of the POST) and sends it again."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer stale"
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            refused = response.request
            refused.headers["Authorization"] = "Bearer fresh"
            yield refused


class _RevokesAfter(_Bearer):
    """Sends the call with a one-time bearer, then a request of its own revoking it, whatever the answer."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer fresh"
        yield request
        yield httpx2.Request("POST", "https://login.example/revoke")


def _orders(sent: list[tuple[str, str, str | None]]) -> httpx2.MockTransport:
    """Answer ``POST /orders`` 303 to ``/orders/1``, and that GET 401 unless it carries ``Bearer fresh``."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.path, request.headers.get("Authorization")))
        if request.url.path == "/orders":
            return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/orders/1"})
        if request.url.path == "/orders/1" and request.headers.get("Authorization") != "Bearer fresh":
            return httpx2.Response(httpx2.codes.UNAUTHORIZED)
        return httpx2.Response(httpx2.codes.OK)

    return httpx2.MockTransport(answer)


async def test_a_flow_may_send_again_the_hop_a_redirected_401_refused() -> None:
    """Let a flow re-authenticate the GET a 303 made of the POST and send that again: it repeats nothing processed.

    The client ended every flow after such a 401, so one that sent the refused GET again, as it should, failed.
    """
    sent: list[tuple[str, str, str | None]] = []
    async with _client(_ResendsTheRefused(), _orders(sent)) as client:
        await client.post("orders", body=_ORDER, expect=nothing)

    assert sent == [
        ("POST", "/orders", "Bearer stale"),
        ("GET", "/orders/1", "Bearer stale"),
        ("GET", "/orders/1", "Bearer fresh"),
    ]


async def test_a_flow_still_sends_what_it_yields_after_a_redirected_calls_success() -> None:
    """Send a request a flow yields after its call succeeded through a 303, as any flow's: only a 401 ends it there."""
    sent: list[tuple[str, str, str | None]] = []
    async with _client(_RevokesAfter(), _orders(sent)) as client:
        await client.post("orders", body=_ORDER, expect=nothing)

    assert [(method, path) for method, path, _ in sent] == [
        ("POST", "/orders"),
        ("GET", "/orders/1"),
        ("POST", "/revoke"),
    ]
