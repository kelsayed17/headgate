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

from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import CallPolicy, Client, Raw, RetryPolicy, SigningAuth, nothing
from headgate.retry import Hedge
from headgate.testing import FakeTransport, TestClock
from tests.integration._support import client
from tests.security._servers import serving
from tests.support.body_auths import NonceInBody, TokenInBody, UnframedNonceInBody, UnframedTokenInBody
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from headgate import Auth, Next

#: The call's own body.
_FORM = b"asset=XBT"

#: The body a ``TokenInBody`` sends with a minted token.
_WITH_TOKEN = b"access_token=tok&" + _FORM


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


async def test_a_middleware_that_rebuilds_the_request_sends_the_body_attach_wrote() -> None:
    """Read the token ``attach`` put in the body from ``request.content``, as the request sends it."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)

    await client(fake, auth=TokenInBody(), middleware=(_Rebuilds(),)).post("x", body=Raw(_FORM), expect=nothing)

    assert [(request.content, request.headers["Content-Length"]) for request in fake.calls] == [
        (_WITH_TOKEN, str(len(_WITH_TOKEN)))
    ]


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
        (UnframedNonceInBody, "POST", b"nonce=1700000000001&" + _FORM),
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

    async def upload() -> AsyncIterator[bytes]:
        yield _FORM

    fake = FakeTransport().reply("POST", "/v1/x", 200)

    await client(fake, auth=UnframedNonceInBody()).post("x", body=Raw(upload()), expect=nothing)

    [sent] = fake.calls
    assert (sent.content, sent.headers.get("Transfer-Encoding"), "Content-Length" in sent.headers) == (
        b"nonce=1700000000001&" + _FORM,
        "chunked",
        False,
    )


#: A length no body these hooks write has.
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


@pytest.mark.parametrize(("auth", "hook"), [(_MisframedToken, "attach"), (_MisframedNonce, "sign")])
async def test_a_hook_that_frames_its_body_by_another_length_is_refused(auth: type[Auth], hook: str) -> None:
    """Refuse it before anything is sent, naming the hook and both lengths, rather than send a request cut short."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)
    pattern = rf"^{auth.__name__}\.{hook} set Content-Length {_WRONG_LENGTH}, but the body it wrote is \d+ bytes: "

    with pytest.raises(TypeError, match=pattern):
        await client(fake, auth=auth()).post("x", body=Raw(_FORM), expect=nothing)
    assert fake.calls == ()


class _ReframesOnly(SigningAuth):
    """A signer that changes the request's ``Content-Length`` and leaves its body alone."""

    credential_headers: ClassVar = frozenset({"api-sign"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["API-Sign"] = "sig"
        request.headers["Content-Length"] = _WRONG_LENGTH


async def test_a_hook_that_changes_the_length_of_a_body_it_leaves_alone_is_refused() -> None:
    """Refuse it before anything is sent: a hook frames only a body it rewrites."""
    fake = FakeTransport().reply("POST", "/v1/x", 200)

    with pytest.raises(TypeError, match=r"^_ReframesOnly\.sign changed content-length, which frames the request"):
        await client(fake, auth=_ReframesOnly()).post("x", body=Raw(_FORM), expect=nothing)
    assert fake.calls == ()
