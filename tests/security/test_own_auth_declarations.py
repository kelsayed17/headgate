# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""An auth of one's own is held to what it declares, as a ``sign`` and an ``attach`` are.

The credential guard takes off an untrusted origin's hop the names an auth declares, and only those, so a name an
auth's flow sets without declaring it (a typo: ``x-api-key`` for ``x-key``) followed a redirect or a next page to any
origin. A ``SigningAuth``'s ``sign`` and a ``CachedTokenAuth``'s ``attach`` were refused for one; an ``Auth``'s own
``async_auth_flow`` was never checked.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, override

import pytest

from headgate import Auth, Client, HttpOptions, nothing
from headgate.testing import FakeTransport

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    import httpx2


class _SetsAHeader(Auth):
    """An auth that declares ``x-key`` and sets ``x-api-key``, a typo."""

    credential_headers: ClassVar = frozenset({"x-key"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"typo"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["X-Api-Key"] = "secret"
        yield request


class _SetsAParameter(Auth):
    """An auth that declares no parameter and adds ``api-key`` to the query."""

    credential_headers: ClassVar = frozenset({"x-key"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"typo"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.url = request.url.copy_add_param("api-key", "secret")
        yield request


@pytest.mark.parametrize(("auth", "name"), [(_SetsAHeader, "x-api-key"), (_SetsAParameter, "api-key")])
async def test_an_auth_of_ones_own_that_sets_a_name_it_does_not_declare_is_refused(auth: type[Auth], name: str) -> None:
    """Refuse the call before anything is sent, naming the auth and what it set, as for a ``sign``."""
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url="https://api.example.test/v1", auth=auth(), http=HttpOptions(transport=fake))

    with pytest.raises(TypeError, match=rf"^{auth.__name__}\.async_auth_flow set {name}, which it does not declare"):
        await built.get("x", expect=nothing)
    assert fake.calls == ()
