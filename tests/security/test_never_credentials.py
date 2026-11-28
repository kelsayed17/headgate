# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A header that names the client, the body or the format it wants is never a credential an auth or middleware declares.

``User-Agent``, ``Content-Type``, ``Accept``, ``Accept-Encoding`` and ``Accept-Language`` go to every origin and keep
no cache entry apart, and httpx2 sets three of them before an auth does, so a ``StaticHeaderAuth`` holding one of
those never sent it. Declared, such a header was dropped from what the cache compares, so requests that differed only
in it were served one entry. Each is refused where the declaration is read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, cast, override

import pytest

from headgate import Auth, Client, SigningAuth, StaticHeaderAuth

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    import httpx2

    from headgate import Next

#: What every refusal says to do instead.
_INSTEAD = r"never a credential: set it with HttpOptions\(headers=\.\.\.\) or a call's headers="


@pytest.mark.parametrize("name", ["Accept", "User-Agent", "Content-Type", "accept-encoding", "Accept-Language"])
def test_a_static_header_auth_refuses_a_header_that_is_never_a_credential(name: str) -> None:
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


def _declaring_signer() -> type:
    class DeclaringSigner(SigningAuth):
        credential_headers: ClassVar = frozenset({"x-signature", "accept"})

        @override
        def sign(self, request: httpx2.Request, now: float) -> None:
            request.headers["X-Signature"] = "sig"

    return DeclaringSigner


@pytest.mark.parametrize("define", [_declaring_auth, _declaring_signer], ids=["auth", "signing-auth"])
def test_an_auth_declaring_a_header_that_is_never_a_credential_is_refused_when_defined(
    define: Callable[[], type],
) -> None:
    """Refuse the class itself, before any client is built with it."""
    with pytest.raises(ValueError, match=rf"\.credential_headers declares (user-agent|accept), .*{_INSTEAD}"):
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
    """Take an auth whose headers are all credentials: only the headers that are never one are refused."""
    Client(base_url="https://api.example", auth=StaticHeaderAuth({"X-Api-Key": "k", "Authorization": "Basic a"}))
