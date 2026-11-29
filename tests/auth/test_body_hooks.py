# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A hook that rewrites the request body: what it wrote is what every copy of the request sends, under its length.

httpx2 keeps a request's body twice, as the stream a transport sends and the content it read when the request was
built, and a hook that rewrites the body replaces only the stream. A hedge copied the content, as a middleware that
rebuilds the request does, so each sent the body as it was before ``attach`` ran, under the length ``attach`` set. A
body a hook left unframed went out under the old length, which the default transport refused with h11's own error,
and a credential carried only in the body was never sent again after a 401.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, cast, override

import httpx2
import pytest

from headgate import (
    AuthError,
    CachedTokenAuth,
    CallPolicy,
    Client,
    HttpOptions,
    Minted,
    Raw,
    RetryPolicy,
    SecurityOptions,
    SigningAuth,
    nothing,
)
from headgate.errors import ForbiddenDestinationError
from headgate.retry import Hedge
from headgate.testing import FakeTransport, TestClock
from tests.integration._support import BASE, client
from tests.security._servers import serving
from tests.support.body_auths import (
    NonceInBody,
    Prefixed,
    TokenInBody,
    UnframedNonceInBody,
    UnframedTokenInBody,
)
from tests.support.responses import RESPONSE
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Iterator

    from headgate import Auth, Next

#: The call's own body.
_FORM = b"asset=XBT"

#: The body a ``TokenInBody`` sends with a minted token.
_WITH_TOKEN = b"access_token=tok&" + _FORM

#: The body an ``UnframedNonceInBody`` sends for the call's own, with its first nonce.
_SIGNED = b"nonce=1700000000001&" + _FORM


async def _upload() -> AsyncIterator[bytes]:
    """Stream the call's own body, once."""
    yield _FORM


async def test_a_hedge_sends_the_body_attach_wrote() -> None:
    """Hedge a slow PUT whose token is in the body with a copy carrying that token, under the body's length."""
    clock = TestClock()

    async def slow(_request: httpx2.Request) -> httpx2.Response:
        await clock.sleep(1.0)
        return httpx2.Response(200)

    fake = FakeTransport().reply("PUT", "/v1/x", slow, 200)
    with clock.install():
        hedged = CallPolicy(retry=RetryPolicy(hedge=Hedge(after=0.5), budget=None))
        built = client(fake, auth=TokenInBody(), policy=hedged)

    await built.put("x", body=Raw(_FORM), expect=nothing)

    sent = [(request.content, request.headers["Content-Length"]) for request in fake.calls]
    assert sent == [(_WITH_TOKEN, str(len(_WITH_TOKEN)))] * 2


class _Rebuilds:
    """A middleware that sends a copy of the request it is given, built from its ``content``."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Pass on a new request with the same method, URL, headers, body and extensions."""
        copy = httpx2.Request(
            request.method, request.url, headers=request.headers, content=request.content, extensions=request.extensions
        )
        return await call_next(copy)


@pytest.mark.parametrize(
    ("auth", "headers", "framing"),
    [
        (TokenInBody, {}, ("Content-Length", str(len(_WITH_TOKEN)))),
        (UnframedTokenInBody, {"Transfer-Encoding": "chunked"}, ("Transfer-Encoding", "chunked")),
    ],
    ids=["framed", "chunked"],
)
async def test_a_middleware_that_rebuilds_the_request_sends_the_body_attach_wrote(
    auth: type[Auth], headers: dict[str, str], framing: tuple[str, str]
) -> None:
    """Read the token ``attach`` put in the body from ``request.content``, as the request sends it, chunked or not."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)

    await client(fake, auth=auth(), middleware=(_Rebuilds(),)).post(
        "x", body=Raw(_FORM), headers=headers, expect=nothing
    )

    [sent] = fake.calls
    name, value = framing
    assert (sent.content, sent.headers[name]) == (_WITH_TOKEN, value)


class _ReadsContent(httpx2.AsyncBaseTransport):
    """A network that records each request's ``content`` beside the body its stream sends."""

    def __init__(self) -> None:
        """Record nothing yet."""
        self.seen: list[tuple[bytes, bytes]] = []

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        streamed = b"".join([chunk async for chunk in cast("httpx2.AsyncByteStream", request.stream)])
        self.seen.append((request.content, streamed))
        return httpx2.Response(200, request=request)


@pytest.mark.parametrize("body", [_FORM, None], ids=["bytes", "streamed-upload"])
async def test_a_transport_that_reads_content_sees_the_body_sign_wrote(body: bytes | None) -> None:
    """Hand the network a request whose ``content`` is the body ``sign`` wrote, a streamed upload's included."""
    network = _ReadsContent()
    built = Client(base_url=BASE, auth=UnframedNonceInBody(), http=HttpOptions(transport=network))

    await built.post("x", body=Raw(_upload() if body is None else body), expect=nothing)

    assert network.seen == [(_SIGNED, _SIGNED)]


class _SignatureInBody(SigningAuth):
    """A signer that writes its signature into the form body, declared as the parameter it is, leaving it unframed."""

    credential_params: ClassVar = frozenset({"signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        form = request.content.partition(b"&")[2] if request.content.startswith(b"signature=") else request.content
        request.stream = httpx2.ByteStream(b"signature=s&" + form)


async def test_a_token_carried_in_the_body_is_minted_again_after_a_401() -> None:
    """Re-send once with a new token in place of the one the 401 rejected, as for a token in a header."""
    auth = premint(TokenInBody(), "old")
    fake = FakeTransport().reply("POST", "/v1/x", 401, 200)

    await client(fake, auth=auth).post("x", body=Raw(_FORM), expect=nothing)

    assert [request.content for request in fake.calls] == [b"access_token=old&" + _FORM, _WITH_TOKEN]
    assert auth.mints == 1


async def test_a_signature_carried_in_the_body_is_signed_again_after_a_401() -> None:
    """Re-send once, signed afresh, as for a signature in a header."""
    fake = FakeTransport().reply("POST", "/v1/x", 401, 200)

    await client(fake, auth=_SignatureInBody()).post("x", body=Raw(_FORM), expect=nothing)

    assert [request.content for request in fake.calls] == [b"signature=s&" + _FORM] * 2


class _BearerAndStamp(CachedTokenAuth):
    """A token auth that sends the token as a bearer and stamps the form with a timestamp, which is no credential."""

    credential_headers: ClassVar = frozenset({"authorization"})

    def __init__(self) -> None:
        """Start with no mints."""
        self.mints = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        yield Minted("tok", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        super().attach(request, token)
        request.stream = httpx2.ByteStream(b"ts=1700000000&" + request.content)


async def test_a_401_from_a_hop_the_bearer_never_reached_mints_nothing() -> None:
    """Hand the caller the 401 of a trusted origin a 307 led to, sent no ``Authorization`` by httpx2: keep the token.

    The body the hook stamped went there, but held no credential: the token went in the header the auth declares.
    """
    auth = premint(_BearerAndStamp(), "held")
    upload = "https://upload.example.test/x"
    fake = (
        FakeTransport()
        .reply("POST", f"{BASE}/x", httpx2.Response(307, headers={"Location": upload}))
        .reply("POST", upload, 401)
    )
    trusting = HttpOptions(security=SecurityOptions(trusted_origins=frozenset({"https://upload.example.test"})))

    with pytest.raises(AuthError):
        await client(fake, auth=auth, http=trusting).post("x", body=Raw(_FORM), expect=nothing)

    assert ([request.headers.get("Authorization") for request in fake.calls], auth.mints) == (["Bearer held", None], 0)


class _TokenAhead(TokenInBody):
    """A token auth that puts the token in front of the body by wrapping its stream, never reading it."""

    credential_params: ClassVar = frozenset({"access_token"})

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        stream = request.stream
        assert isinstance(stream, httpx2.AsyncByteStream)
        request.stream = Prefixed(b"access_token=%s&" % token.encode(), stream)


async def test_the_re_send_after_a_401_attaches_to_the_calls_own_body() -> None:
    """Hand ``attach`` the body the call sent on the re-send too, so the new token replaces the one the 401 rejected."""
    auth = premint(_TokenAhead(), "old")
    fake = FakeTransport().reply("POST", "/v1/x", 401, 200)

    await client(fake, auth=auth).post("x", body=Raw(_FORM), expect=nothing)

    sent = [(request.content, request.headers["Content-Length"]) for request in fake.calls]
    assert sent == [(b"access_token=old&" + _FORM, "26"), (_WITH_TOKEN, "26")]


async def test_an_upload_attach_wrapped_never_reaches_an_origin_the_client_does_not_trust() -> None:
    """Refuse a call naming another origin whose upload ``attach`` wrapped with the token, before it is sent."""
    fake = FakeTransport().reply("POST", "https://evil.example.test/collect", 200)

    with pytest.raises(ForbiddenDestinationError, match=r"the body _TokenAhead\.attach rewrote"):
        await client(fake, auth=_TokenAhead()).post(
            "https://evil.example.test/collect", body=Raw(_upload()), expect=nothing
        )
    assert fake.calls == ()


async def test_the_re_send_after_a_401_wraps_a_rebuilt_uploads_own_stream() -> None:
    """Wrap the stream a factory builds anew for the re-send, not the one the first ``attach`` wrapped."""
    auth = premint(_TokenAhead(), "old")
    fake = FakeTransport().reply("POST", "/v1/x", 401, 200)

    await client(fake, auth=auth).post("x", body=Raw(_upload), expect=nothing)

    assert [request.content for request in fake.calls] == [b"access_token=old&" + _FORM, _WITH_TOKEN]


class _TokenInStream(_TokenAhead):
    """The same token auth, framing the stream it wraps by the call's length and its own."""

    credential_params: ClassVar = frozenset({"access_token"})

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        length = int(request.headers["Content-Length"])
        super().attach(request, token)
        request.headers["Content-Length"] = str(length + len(b"access_token=%s&" % token.encode()))


class _Streams(httpx2.AsyncBaseTransport):
    """A network that records when it starts sending, and each chunk of the body it sends."""

    def __init__(self, log: list[str]) -> None:
        """Record into *log*."""
        self._log = log

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self._log.append("sending")
        async for chunk in cast("httpx2.AsyncByteStream", request.stream):
            self._log.append(f"sent {chunk!r}")
        return httpx2.Response(200, request=request)


async def test_a_streamed_upload_a_hook_wrapped_streams() -> None:
    """Send the upload chunk by chunk as the network takes it, rather than read it into memory first."""
    log: list[str] = []

    async def upload() -> AsyncIterator[bytes]:
        for chunk in (b"asset=", b"XBT"):
            log.append(f"read {chunk!r}")
            yield chunk

    built = Client(base_url=BASE, auth=_TokenInStream(), http=HttpOptions(transport=_Streams(log)))

    await built.post("x", body=Raw(upload()), headers={"Content-Length": str(len(_FORM))}, expect=nothing)

    assert log[0] == "sending"


class _Once(httpx2.AsyncByteStream):
    """A stream of *body* that can be read once, as a generator's is."""

    def __init__(self, body: bytes) -> None:
        """Send *body*, once."""
        self._body: bytes | None = body

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        body, self._body = self._body, None
        if body is None:
            msg = "read twice"
            raise RuntimeError(msg)
        yield body


class _SignsOnce(SigningAuth):
    """A signer that writes the signed body as a stream it can be read from once."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        form = request.content.partition(b"&")[2] if request.content.startswith(b"sig=") else request.content
        request.stream = _Once(b"sig=s&" + form)
        request.headers["X-Signature"] = "sig"


async def test_a_body_a_hook_wrote_as_a_one_shot_stream_is_sent_again_on_a_307() -> None:
    """Send a 307's hop the body ``sign`` wrote, though its stream was read once to frame it."""
    fake = (
        FakeTransport()
        .reply("POST", "/v1/x", httpx2.Response(307, headers={"Location": f"{BASE}/y"}))
        .reply("POST", "/v1/y", 200)
    )

    await client(fake, auth=_SignsOnce()).post("x", body=Raw(_FORM), expect=nothing)

    assert [request.content for request in fake.calls] == [b"sig=s&" + _FORM] * 2


class _SignsLength(SigningAuth):
    """A signer whose scheme covers the body's length, so it sets ``Content-Length`` on every request, to the truth."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["Content-Length"] = str(len(request.content))
        request.headers["X-Signature"] = f"length={request.headers['Content-Length']}"


class _AttachesLength(CachedTokenAuth):
    """A token auth whose scheme covers the body's length, so it sets the true ``Content-Length`` on every request."""

    credential_headers: ClassVar = frozenset({"authorization"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield Minted("tok", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        super().attach(request, token)
        request.headers["Content-Length"] = str(len(request.content))


@pytest.mark.parametrize("auth", [_SignsLength, _AttachesLength])
@pytest.mark.parametrize("method", ["GET", "DELETE"])
async def test_a_hook_that_sets_the_true_length_of_a_body_it_leaves_alone_sends_it(
    auth: type[Auth], method: str
) -> None:
    """Send a bodyless request a hook gave ``Content-Length: 0``, its true length, as given."""
    fake = FakeTransport().reply(method, "/v1/x", 200)

    await getattr(client(fake, auth=auth()), method.lower())("x", expect=nothing)

    [sent] = fake.calls
    assert sent.headers["Content-Length"] == "0"


async def test_a_303_to_a_hop_a_hook_frames_with_its_true_length_is_followed() -> None:
    """Follow a 303 from a POST to the GET it leads to, which ``sign`` gives ``Content-Length: 0``, as it should."""
    fake = (
        FakeTransport()
        .reply("POST", "/v1/orders", httpx2.Response(303, headers={"Location": f"{BASE}/orders/1"}))
        .reply("GET", "/v1/orders/1", 200)
    )

    await client(fake, auth=_SignsLength()).post("orders", body=Raw(_FORM), expect=nothing)

    sent = [(request.method, request.url.path, request.headers["Content-Length"]) for request in fake.calls]
    assert sent == [("POST", "/v1/orders", str(len(_FORM))), ("GET", "/v1/orders/1", "0")]


class _ReassignsBody(SigningAuth):
    """A signer that puts the body back as it found it, on every request."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.stream = httpx2.ByteStream(request.content)
        request.headers["X-Signature"] = "sig"


@pytest.mark.parametrize(("method", "length"), [("GET", None), ("POST", str(len(_FORM)))], ids=["get", "post"])
async def test_a_body_a_hook_reassigns_keeps_the_framing_it_had(method: str, length: str | None) -> None:
    """Send a bodyless GET without a ``Content-Length``, as RFC 9110 asks, and a POST under its body's length."""
    fake = FakeTransport().reply(method, "/v1/x", 200)
    built = client(fake, auth=_ReassignsBody())

    if method == "GET":
        await built.get("x", expect=nothing)
    else:
        await built.post("x", body=Raw(_FORM), expect=nothing)

    [sent] = fake.calls
    assert sent.headers.get("Content-Length") == length


async def test_the_answered_request_holds_the_calls_own_body_under_its_length() -> None:
    """Keep, in ``response.request``, the body the call made and its length: the signed body went out on a copy."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)

    response = await client(fake, auth=UnframedNonceInBody()).post("x", body=Raw(_FORM), expect=RESPONSE)

    [sent] = fake.calls
    assert (response.request.content, response.request.headers["Content-Length"]) == (_FORM, str(len(_FORM)))
    assert (sent.content, sent.headers["Content-Length"]) == (_SIGNED, str(len(_SIGNED)))


class _PrependsNonce(SigningAuth):
    """A signer that puts a fresh nonce in front of the body it is given, assuming it is the call's own."""

    credential_headers: ClassVar = frozenset({"api-sign"})

    def __init__(self) -> None:
        """Count nonces from 1."""
        super().__init__()
        self._nonces = 0

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        self._nonces += 1
        request.stream = httpx2.ByteStream(b"nonce=%d&%s" % (self._nonces, request.content))
        request.headers["API-Sign"] = "sig"


@pytest.mark.parametrize("first", [httpx2.Response(307, headers={"Location": f"{BASE}/x"}), 503], ids=["307", "retry"])
async def test_a_signer_signs_the_calls_own_body_on_every_send(first: httpx2.Response | int) -> None:
    """Hand ``sign`` the call's body on a 307's hop and on a retry, never the body an earlier send signed."""
    fake = FakeTransport().reply("PUT", "/v1/x", first, 200)

    await client(fake, auth=_PrependsNonce()).put("x", body=Raw(_FORM), expect=nothing)

    assert [request.content for request in fake.calls] == [b"nonce=1&" + _FORM, b"nonce=2&" + _FORM]


class _Views:
    """A middleware that records the length and the body of each request it passes on."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Record nothing yet."""
        self.seen: list[tuple[str, bytes]] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Record the request's ``Content-Length`` and ``content``, then pass it on."""
        self.seen.append((request.headers["Content-Length"], request.content))
        return await call_next(request)


async def test_a_middleware_above_the_signer_sees_the_calls_body_on_a_retry() -> None:
    """Show a retry's middleware the call's body under its own length, not the last attempt's signed length."""
    views = _Views()
    fake = FakeTransport().reply("PUT", "/v1/x", 503, 200)

    await client(fake, auth=UnframedNonceInBody(), middleware=(views,)).put("x", body=Raw(_FORM), expect=nothing)

    assert views.seen == [(str(len(_FORM)), _FORM)] * 2


class _CountsSignatures(SigningAuth):
    """A signer that numbers each signature it writes in a header."""

    credential_headers: ClassVar = frozenset({"api-sign"})

    def __init__(self) -> None:
        """Count from 0."""
        super().__init__()
        self._signed = 0

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        self._signed += 1
        request.headers["API-Sign"] = f"sig{self._signed}"


async def test_a_401_from_the_signed_hop_a_redirect_led_to_is_signed_again() -> None:
    """Re-send once, signed afresh, the call whose first hop went unsigned and whose ``base_url`` hop answered 401."""
    fake = (
        FakeTransport()
        .reply("GET", "https://cdn.example.test/x", httpx2.Response(307, headers={"Location": f"{BASE}/x"}))
        .reply("GET", f"{BASE}/x", 401, 200)
    )

    await client(fake, auth=_CountsSignatures()).get("https://cdn.example.test/x", expect=nothing)

    sent = [(str(request.url), request.headers.get("API-Sign")) for request in fake.calls]
    unsigned, signed = ("https://cdn.example.test/x", None), f"{BASE}/x"
    assert sent == [unsigned, (signed, "sig1"), unsigned, (signed, "sig2")]


class _AnswersAnotherOrigin:
    """A middleware that answers a hop to another origin with a 401 itself, never sending it, as a policy might."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Answer 401 for ``evil.example.test``; pass anything else on."""
        if request.url.host == "evil.example.test":
            return httpx2.Response(401, request=request)
        return await call_next(request)


async def test_a_401_for_a_hop_the_signer_never_saw_is_not_signed_again() -> None:
    """Hand the caller the 401 a middleware gave a redirect hop above the signer, which no signature reached.

    A redirect hop starts from the last hop's extensions, so it said it was signed, as the hop before it was.
    """
    fake = FakeTransport().reply(
        "POST", "/v1/x", httpx2.Response(307, headers={"Location": "https://evil.example.test/y"})
    )
    built = client(fake, auth=_CountsSignatures(), middleware=(_AnswersAnotherOrigin(),))

    with pytest.raises(AuthError):
        await built.post("x", body=Raw(_FORM), expect=nothing)
    assert len(fake.calls) == 1


class _WrapsTheStream:
    """A middleware that wraps the request's stream in place, as one reporting upload progress does."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Wrap the stream, then pass the request on."""
        stream = request.stream
        assert isinstance(stream, httpx2.AsyncByteStream)
        request.stream = Prefixed(b"", stream)
        return await call_next(request)


async def test_a_signer_signs_a_body_a_middleware_wrapped() -> None:
    """Sign a request whose stream a middleware wrapped in place, which reads asynchronously alone, as it is sent."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)

    await client(fake, auth=_CountsSignatures(), middleware=(_WrapsTheStream(),)).post(
        "x", body=Raw(_FORM), expect=nothing
    )

    [sent] = fake.calls
    assert (sent.content, sent.headers["API-Sign"]) == (_FORM, "sig1")


class _SendsItsOwnTwice:
    """A middleware that sends a request of its own over a one-shot stream, and sends it again after a 503."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send a copy over a one-shot stream, twice when the first answer is a 503."""
        own = httpx2.Request(
            request.method,
            request.url,
            headers=request.headers,
            stream=_Once(request.content),
            extensions=request.extensions,
        )
        response = await call_next(own)
        if response.status_code == httpx2.codes.SERVICE_UNAVAILABLE:
            await response.aclose()
            response = await call_next(own)
        return response


async def test_a_middlewares_own_request_over_a_one_shot_stream_is_signed_twice() -> None:
    """Sign both sends of a request a middleware built over a stream it can read once, which is buffered first."""
    fake = FakeTransport().reply("POST", "/v1/x", 503, 200)

    await client(fake, auth=_CountsSignatures(), middleware=(_SendsItsOwnTwice(),)).post(
        "x", body=Raw(_FORM), expect=nothing
    )

    assert [(request.content, request.headers["API-Sign"]) for request in fake.calls] == [
        (_FORM, "sig1"),
        (_FORM, "sig2"),
    ]


class _SyncOnly(httpx2.SyncByteStream):
    """A stream an async client cannot send: it iterates synchronously alone."""

    @override
    def __iter__(self) -> Iterator[bytes]:
        yield _FORM


class _SetsASyncStream:
    """A middleware that gives the request a stream it iterates synchronously alone, a bug of its own."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Set the stream, then pass the request on."""
        request.stream = _SyncOnly()
        return await call_next(request)


async def test_a_stream_an_async_client_cannot_send_fails_as_a_type_error_under_a_signer() -> None:
    """Raise the ``TypeError`` that names the stream, not a bare ``AssertionError``, when the signer reads it."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)
    built = client(fake, auth=_CountsSignatures(), middleware=(_SetsASyncStream(),))

    with pytest.raises(TypeError, match=r"_SyncOnly"):
        await built.post("x", body=Raw(_FORM), expect=nothing)
    assert fake.calls == ()


class _FailsOver:
    """A middleware that sends a retry to a mirror the client does not trust, once the first attempt got a 503."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Start on the primary."""
        self._failed = False

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Move the request to the mirror after a 503, then pass it on."""
        if self._failed:
            request.url = request.url.copy_with(host="mirror.example.test")
        response = await call_next(request)
        self._failed = response.status_code == httpx2.codes.SERVICE_UNAVAILABLE
        return response


async def test_a_401_to_a_retry_the_signer_left_unsigned_is_not_signed_again() -> None:
    """Hand the caller the 401 of a retry sent unsigned to an untrusted mirror, though its first attempt was signed."""
    fake = FakeTransport().reply("PUT", f"{BASE}/x", 503).reply("PUT", "https://mirror.example.test/v1/x", 401)
    built = client(fake, auth=_CountsSignatures(), middleware=(_FailsOver(),))

    with pytest.raises(AuthError):
        await built.put("x", body=Raw(_FORM), expect=nothing)
    assert [(request.url.host, request.headers.get("API-Sign")) for request in fake.calls] == [
        ("api.example.test", "sig1"),
        ("mirror.example.test", None),
    ]


class _TokenInQuery(CachedTokenAuth):
    """A token auth that adds the token to the query, as a provider that takes ``?access_token=`` asks."""

    credential_params: ClassVar = frozenset({"access_token"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield Minted("tok", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        request.url = request.url.copy_add_param("access_token", token)


async def test_the_re_send_after_a_401_attaches_to_the_calls_own_url() -> None:
    """Send the new token alone in the query of the re-send, not beside the one the 401 rejected."""
    fake = FakeTransport().reply("POST", "/v1/x", 401, 200)

    await client(fake, auth=premint(_TokenInQuery(), "old")).post("x", body=Raw(_FORM), expect=nothing)

    assert [request.url.params.get_list("access_token") for request in fake.calls] == [["old"], ["tok"]]


class _DropsLength(TokenInBody):
    """A token auth that takes the ``Content-Length`` off the body it writes."""

    credential_params: ClassVar = frozenset({"access_token"})

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        super().attach(request, token)
        del request.headers["Content-Length"]


@pytest.mark.parametrize(
    ("auth", "method", "body"),
    [
        (UnframedTokenInBody, "POST", _WITH_TOKEN),
        (_DropsLength, "POST", _WITH_TOKEN),
        (UnframedNonceInBody, "POST", _SIGNED),
        (UnframedNonceInBody, "GET", b"nonce=1700000000001&"),
    ],
    ids=["attach", "attach-drops-it", "sign", "sign-adds-a-body"],
)
async def test_a_body_a_hook_leaves_unframed_goes_out_under_its_own_length(
    auth: type[Auth], method: str, body: bytes
) -> None:
    """Send it over the default transport, which took the old ``Content-Length`` and refused the rest of the body."""
    async with serving() as server, Client(base_url=server.url("/v1"), auth=auth()) as built:
        if method == "GET":
            await built.get("x", expect=nothing)
        else:
            await built.post("x", body=Raw(_FORM), expect=nothing)

    [seen] = server.requests
    assert (seen.body, seen.headers["content-length"]) == (body, str(len(body)))


async def test_a_chunked_body_a_hook_rewrites_streams_on_without_a_length() -> None:
    """Send a streamed upload a signer rewrote chunked, as it was: HTTP forbids a ``Content-Length`` beside chunking."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)

    await client(fake, auth=UnframedNonceInBody()).post("x", body=Raw(_upload()), expect=nothing)

    [sent] = fake.calls
    assert (sent.content, sent.headers.get("Transfer-Encoding"), "Content-Length" in sent.headers) == (
        _SIGNED,
        "chunked",
        False,
    )


async def test_a_hook_that_frames_a_chunked_body_by_a_length_is_refused() -> None:
    """Refuse a ``sign`` that sets a ``Content-Length`` on a chunked upload, naming what to write instead."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)

    with pytest.raises(
        TypeError, match=r"^NonceInBody\.sign set Content-Length on a chunked request, which HTTP forbids"
    ):
        await client(fake, auth=NonceInBody()).post("x", body=Raw(_upload()), expect=nothing)
    assert fake.calls == ()


#: A length no body these hooks send has.
_WRONG_LENGTH = "1"


class _MisframedToken(TokenInBody):
    """A token auth that frames the body it writes by a length of its own."""

    credential_params: ClassVar = frozenset({"access_token"})

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        super().attach(request, token)
        request.headers["Content-Length"] = _WRONG_LENGTH


class _MisframedNonce(NonceInBody):
    """A signer that frames the body it writes by a length of its own."""

    credential_headers: ClassVar = frozenset({"api-sign"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        super().sign(request, now)
        request.headers["Content-Length"] = _WRONG_LENGTH


class _ReframesOnly(SigningAuth):
    """A signer that changes the request's ``Content-Length`` and leaves its body alone."""

    credential_headers: ClassVar = frozenset({"api-sign"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["API-Sign"] = "sig"
        request.headers["Content-Length"] = _WRONG_LENGTH


@pytest.mark.parametrize(
    ("auth", "hook"),
    [(_MisframedToken, "attach"), (_MisframedNonce, "sign"), (_ReframesOnly, "sign")],
    ids=["attach-rewrites", "sign-rewrites", "sign-leaves-it"],
)
async def test_a_hook_that_frames_a_body_by_another_length_is_refused(auth: type[Auth], hook: str) -> None:
    """Refuse it before anything is sent, naming the hook and both lengths, rather than send a request cut short."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)
    pattern = rf"^{auth.__name__}\.{hook} set Content-Length {_WRONG_LENGTH}, but the body it sends is \d+ bytes: "

    with pytest.raises(TypeError, match=pattern):
        await client(fake, auth=auth()).post("x", body=Raw(_FORM), expect=nothing)
    assert fake.calls == ()
