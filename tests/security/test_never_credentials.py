# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""No auth or middleware declares, as a credential, a header the client or httpx2 sets on requests.

``User-Agent``, ``Content-Type`` and the ``Accept`` headers name the client, the body or the format it wants, never a
caller, and go to every origin. httpx2 sets three of them before an auth does, so a ``StaticHeaderAuth`` holding one
of those never sent it; and declared, any of them was dropped from what the cache compares, so requests that differed
only in it were served one entry. httpx2 also puts ``Host``, ``Connection`` and a body's ``Content-Length`` or
``Transfer-Encoding`` on every request before an auth runs, so a ``SigningAuth`` declaring one took each request for
one its caller had signed, and signed none. Each is refused where the declaration is read, and a hook may set any of
them without declaring it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, cast, override

import httpx2
import pytest

from headgate import Auth, CachedTokenAuth, Client, HttpOptions, Minted, SigningAuth, StaticHeaderAuth
from tests.support.responses import RESPONSE

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from headgate import Next

#: What every refusal says to do instead.
_INSTEAD = r"never a credential: declare only what carries one; a hook may set it without declaring it"


@pytest.mark.parametrize(
    "name",
    ["Accept", "User-Agent", "Content-Type", "accept-encoding", "Accept-Language", "Host", "Connection"],
)
def test_a_static_header_auth_refuses_a_header_the_client_or_httpx2_sets(name: str) -> None:
    """Refuse it where the auth is built, naming the header, which is never a caller's."""
    with pytest.raises(ValueError, match=rf"^StaticHeaderAuth\(headers=\) declares {name.lower()}, .*{_INSTEAD}"):
        StaticHeaderAuth({"X-Api-Key": "k", name: "v"})


def _declaring_auth() -> type:
    class Declaring(Auth):
        credential_headers: ClassVar = frozenset({"authorization", "user-agent"})
        credential_params: ClassVar = frozenset[str]()

        @override
        def credential_identity(self) -> bytes:
            return b"k"

        @override
        async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            yield request

    return Declaring


def _signing_the_host() -> type:
    class SigningTheHost(SigningAuth):
        """A SigV4-like signer that declares the host it signs, which httpx2 put on the request already."""

        credential_headers: ClassVar = frozenset({"authorization", "host", "x-amz-date"})

        @override
        def sign(self, request: httpx2.Request, now: float) -> None:
            request.headers["Authorization"] = "sig"

    return SigningTheHost


@pytest.mark.parametrize("define", [_declaring_auth, _signing_the_host], ids=["auth", "signing-auth-host"])
def test_an_auth_declaring_one_is_refused_when_defined(define: Callable[[], type]) -> None:
    """Refuse the class itself, before any client is built with it."""
    with pytest.raises(ValueError, match=rf"\.credential_headers declares (user-agent|host), .*{_INSTEAD}"):
        define()


#: An auth declaring such a header through a property, which only an instance reads.
_DeclaringByProperty = type(
    "_DeclaringByProperty",
    (Auth,),
    {
        "credential_headers": property(lambda _self: frozenset({"x-api-key", "content-type"})),
        "credential_params": property(lambda _self: frozenset[str]()),
        "credential_identity": lambda _self: b"k",
    },
)


def test_a_client_refuses_an_auth_declaring_one_through_a_property() -> None:
    """Refuse, when the client is built, a declaration the class definition could not see."""
    with pytest.raises(
        ValueError, match=rf"^_DeclaringByProperty\.credential_headers declares content-type, .*{_INSTEAD}"
    ):
        Client(base_url="https://api.example", auth=cast("Any", _DeclaringByProperty)())


class _Negotiating:
    """A middleware that declares the language it asks for as a credential."""

    credential_headers: ClassVar = frozenset({"accept-language"})
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        request.headers["Accept-Language"] = "en"
        return await call_next(request)


def test_a_middleware_declaring_one_is_refused_when_the_client_is_built() -> None:
    """Refuse the middleware when the client is built, naming it and the header."""
    with pytest.raises(ValueError, match=rf"^_Negotiating\.credential_headers declares accept-language, .*{_INSTEAD}"):
        Client(base_url="https://api.example", middleware=(_Negotiating(),))


def test_an_auth_declaring_only_credentials_is_taken() -> None:
    """Take an auth whose headers are all credentials: only the headers the client or httpx2 sets are refused."""
    Client(base_url="https://api.example", auth=StaticHeaderAuth({"X-Api-Key": "k", "Authorization": "Basic a"}))


class _SigningAsJson(SigningAuth):
    """A signer that also sets the body's type, which it may leave undeclared."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["Content-Type"] = "application/json"
        request.headers["X-Signature"] = "sig"


class _TokenInFrench(CachedTokenAuth):
    """A token auth whose attach also asks for a language, which it may leave undeclared."""

    credential_headers: ClassVar = frozenset({"authorization"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield Minted("tok", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        super().attach(request, token)
        request.headers["Accept-Language"] = "fr"


@pytest.mark.parametrize(
    ("auth", "header", "value"),
    [(_SigningAsJson(), "Content-Type", "application/json"), (_TokenInFrench(), "Accept-Language", "fr")],
    ids=["signer-content-type", "token-accept-language"],
)
async def test_a_hook_sets_one_without_declaring_it(auth: Auth, header: str, value: str) -> None:
    """Send what a ``sign`` or an ``attach`` sets of these headers, undeclared: it may not declare them, so it need not.

    Both refusals stood together: the hook had to declare what it set, and could declare none of these.
    """
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200)

    client = Client(base_url="https://api.example", auth=auth, http=HttpOptions(transport=httpx2.MockTransport(answer)))
    async with client:
        await client.get("x", expect=RESPONSE)

    (request,) = sent
    assert request.headers[header] == value
