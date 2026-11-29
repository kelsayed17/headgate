# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""An auth of one's own is held to what it declares, as a ``sign`` and an ``attach`` are.

The credential guard takes off an untrusted origin's hop the names an auth declares, and only those, so a name an
auth's flow sets without declaring it (a typo: ``x-api-key`` for ``x-key``) followed a redirect or a next page to any
origin. A ``SigningAuth``'s ``sign`` and a ``CachedTokenAuth``'s ``attach`` were refused for one; an ``Auth``'s own
``async_auth_flow`` was never checked. The check is on every request the flow sends: one it builds in the call's place,
or one of its own (a token exchange), carried an undeclared name past a check of the call's request alone. A flow is
held to what it sets itself, not to what the send changed on its request before the flow sent it again (a
middleware's header, the guard's ``Host`` for another origin), nor to the headers the guard always withholds.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import Auth, Client, HttpOptions, nothing
from headgate.security._credentials import CHAIN_ORIGIN
from headgate.testing import FakeTransport

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator

    from headgate import Next

_BASE = "https://api.example.test/v1"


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
    built = Client(base_url=_BASE, auth=auth(), http=HttpOptions(transport=fake))

    with pytest.raises(TypeError, match=rf"^{auth.__name__}\.async_auth_flow set {name}, which it does not declare"):
        await built.get("x", expect=nothing)
    assert fake.calls == ()


class _SendsAnother(Auth):
    """An auth whose flow sends a request it built from the call's with *build*, rather than the call's own."""

    credential_headers: ClassVar = frozenset({"x-key"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, build: Callable[[httpx2.Request], httpx2.Request]) -> None:
        """Send what *build* makes of the call's request."""
        self._build = build

    @override
    def credential_identity(self) -> bytes:
        return b"typo"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        yield self._build(request)


def _rebuilt(request: httpx2.Request, *, extensions: bool, add: str = "X-Api-Key") -> httpx2.Request:
    """Return a new request in *request*'s place carrying the header *add*, with *request*'s extensions or none."""
    headers = {**request.headers, add: "secret"}
    kept = request.extensions if extensions else {}
    return httpx2.Request(request.method, request.url, headers=headers, extensions=kept)


def _exchange(_request: httpx2.Request) -> httpx2.Request:
    """Return a token request of the flow's own, carrying a client secret in a header it does not declare."""
    return httpx2.Request("POST", "https://api.example.test/oauth/token", headers={"X-Client-Secret": "secret"})


def _with_a_parameter(request: httpx2.Request) -> httpx2.Request:
    """Return a new request in *request*'s place with the query parameter ``api-key`` added."""
    url = request.url.copy_add_param("api-key", "secret")
    return httpx2.Request(request.method, url, headers=request.headers.copy())


@pytest.mark.parametrize(
    ("build", "name"),
    [
        (lambda request: _rebuilt(request, extensions=False), "x-api-key"),
        (lambda request: _rebuilt(request, extensions=True), "x-api-key"),
        (_with_a_parameter, "api-key"),
        (_exchange, "x-client-secret"),
    ],
    ids=["rebuilt", "rebuilt-with-extensions", "rebuilt-with-a-parameter", "token-exchange"],
)
async def test_a_request_a_flow_builds_is_held_to_its_declarations(
    build: Callable[[httpx2.Request], httpx2.Request], name: str
) -> None:
    """Refuse a name the flow did not declare on a request it built, as on the call's own, before anything is sent.

    Only the call's own request was checked, so a flow that sent a copy of it (or a request of its own) with an
    undeclared header sent it on to whatever origin a redirect named.
    """
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=_SendsAnother(build), http=HttpOptions(transport=fake))

    with pytest.raises(TypeError, match=rf"^_SendsAnother\.async_auth_flow set {name}, which it does not declare"):
        await built.get("x", expect=nothing)
    assert fake.calls == ()


async def test_a_flow_may_send_a_request_it_built_carrying_what_it_declares() -> None:
    """Send a request built in the call's place whose only new header is one the auth declares."""
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    auth = _SendsAnother(lambda request: _rebuilt(request, extensions=True, add="X-Key"))
    built = Client(base_url=_BASE, auth=auth, http=HttpOptions(transport=fake))

    await built.get("x", expect=nothing)

    [sent] = fake.calls
    assert sent.headers["x-key"] == "secret"


class _Challenged(Auth):
    """An auth that sends the call's request bare, and again with its credential once a 401 asks for one."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"challenged"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            request.headers["Authorization"] = "Digest answer"
            yield request


class _Traces:
    """A middleware that stamps every attempt with a trace header, on the request it is handed."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Stamp *request*, then send it on."""
        request.headers["X-Trace"] = "1"
        return await call_next(request)


async def test_a_flow_is_not_held_to_a_header_a_middleware_set_on_its_request() -> None:
    """Answer a 401 with the flow's credential, though a middleware stamped the request the flow sends again.

    The middleware's header was on the request when the flow sent it again after the 401, so the flow was refused for
    setting it.
    """
    fake = FakeTransport().reply("GET", "/v1/x", 401, 200)
    built = Client(base_url=_BASE, auth=_Challenged(), http=HttpOptions(transport=fake), middleware=[_Traces()])

    await built.get("x", expect=nothing)

    assert [call.headers.get("authorization") for call in fake.calls] == [None, "Digest answer"]


async def test_a_flow_is_not_held_to_the_host_the_guard_gave_its_request() -> None:
    """Send the call again after a 401, though the guard renamed the client-wide ``Host`` for the other origin.

    The guard's ``Host`` was on the request when the flow sent it again, so the flow was refused for changing a header
    that frames it.
    """
    fake = FakeTransport().reply("GET", "https://other.example.test/x", 401, 200)
    http = HttpOptions(transport=fake, headers={"Host": "api.example.test"})
    built = Client(base_url=_BASE, auth=_Challenged(), http=http)

    await built.get("https://other.example.test/x", expect=nothing)

    assert [call.headers["host"] for call in fake.calls] == ["other.example.test"] * 2


class Digest(Auth, httpx2.DigestAuth):
    """The guide's digest auth: httpx2's own flow, with the declarations added."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"user:pass"


async def test_a_flow_may_send_what_the_guard_always_withholds_without_declaring_it() -> None:
    """Answer a digest challenge that sets a cookie: httpx2's flow sends the cookie back, and the guard withholds it.

    The guard withholds ``Cookie`` (with ``Authorization`` and ``Proxy-Authorization``) from every origin it does not
    trust whatever the auth declares, so a flow that sets one is not refused for it.
    """
    challenge = {"WWW-Authenticate": 'Digest realm="api", nonce="abc", qop="auth"', "Set-Cookie": "session=1; Path=/"}
    fake = FakeTransport().reply("GET", "/v1/x", httpx2.Response(401, headers=challenge), 200)
    built = Client(base_url=_BASE, auth=Digest("user", "pass"), http=HttpOptions(transport=fake))

    await built.get("x", expect=nothing)

    retry = fake.calls[1]
    assert (retry.headers["cookie"], retry.headers["authorization"].split()[0]) == ("session=1", "Digest")


class _SyncFlow(Auth):
    """An auth written as httpx2's synchronous ``auth_flow``, which sets ``x-api-key``, a typo."""

    credential_headers: ClassVar = frozenset({"x-key"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"typo"

    @override
    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        request.headers["X-Api-Key"] = "secret"
        yield request


async def test_a_refused_flow_is_named_as_it_was_written() -> None:
    """Name ``auth_flow`` for an auth that wrote httpx2's ``auth_flow``, which httpx2's ``async_auth_flow`` runs."""
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=_SyncFlow(), http=HttpOptions(transport=fake))

    with pytest.raises(TypeError, match=r"^_SyncFlow\.auth_flow set x-api-key, which it does not declare"):
        await built.get("x", expect=nothing)


class _RebuildsFromSaved(Auth):
    """An auth that answers a 401 with a request rebuilt from the headers the call's request had before it was sent."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"saved"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        saved = request.headers.copy()
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            saved["Authorization"] = "Digest answer"
            yield httpx2.Request(request.method, request.url, headers=saved, extensions=request.extensions)


async def test_a_request_a_flow_builds_may_carry_any_name_the_calls_request_carried() -> None:
    """Send a rebuild carrying a client-wide header the guard took off the call's request for the other origin.

    The rebuild was measured against the call's request as the send left it, without the header the guard withheld,
    so the flow was refused for setting it, though the guard withholds it again.
    """
    fake = FakeTransport().reply("GET", "https://other.example.test/x", 401, 200)
    http = HttpOptions(transport=fake, headers={"X-Tenant": "acme"})
    built = Client(base_url=_BASE, auth=_RebuildsFromSaved(), http=http)

    await built.get("https://other.example.test/x", expect=nothing)

    assert [call.headers.get("x-tenant") for call in fake.calls] == [None, None]


class _DeclaresLate(Auth):
    """An auth whose declared headers, a property, gain ``x-late`` after the client is built, and whose flow sets it."""

    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Declare ``x-key`` alone, for now."""
        self.declared = frozenset({"x-key"})

    @property
    @override
    def credential_headers(self) -> frozenset[str]:
        return self.declared

    @override
    def credential_identity(self) -> bytes:
        return b"late"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["X-Late"] = "secret"
        yield request


async def test_a_flow_is_held_to_the_declarations_the_client_was_built_with() -> None:
    """Refuse a name the auth came to declare after the client was built, which the guard does not withhold.

    The check read the declarations live, while the guard read them once, so the name passed and followed a redirect.
    """
    auth = _DeclaresLate()
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=auth, http=HttpOptions(transport=fake))
    auth.declared = frozenset({"x-key", "x-late"})

    with pytest.raises(TypeError, match=r"^_DeclaresLate\.async_auth_flow set x-late, which it does not declare"):
        await built.get("x", expect=nothing)
    assert fake.calls == ()


def _marked_as_a_mint_hop(request: httpx2.Request) -> httpx2.Request:
    """Return a request in *request*'s place with an undeclared header, marked as a mint hop for another origin."""
    marked = {CHAIN_ORIGIN: "https://elsewhere.example.test"}
    return httpx2.Request(request.method, request.url, headers={"X-Api-Key": "secret"}, extensions=marked)


async def test_a_flows_request_marked_as_a_mint_hop_is_still_held_to_its_declarations() -> None:
    """Hold a plain flow's request to its declarations, though it carries the mark a mint hop is exempt by.

    Only a ``CachedTokenAuth``'s mint hops are exempt: the guard keeps them to the origin their mint addressed. A flow
    that marked a request of its own skipped the check, and the guard then trusted the origin it named.
    """
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=_SendsAnother(_marked_as_a_mint_hop), http=HttpOptions(transport=fake))

    with pytest.raises(TypeError, match=r"^_SendsAnother\.async_auth_flow set x-api-key, which it does not declare"):
        await built.get("x", expect=nothing)
    assert fake.calls == ()


class _RebuildsFromSent(Auth):
    """An auth that answers a 401 with a request rebuilt from the headers the call's request came back with."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"sent"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            headers = {**request.headers, "Authorization": "Digest answer"}
            yield httpx2.Request(request.method, request.url, headers=headers, extensions=request.extensions)


async def test_a_request_a_flow_builds_may_carry_a_name_the_send_added_to_the_calls_request() -> None:
    """Send a rebuild that copies a middleware's header, which the send left on the call's request."""
    fake = FakeTransport().reply("GET", "/v1/x", 401, 200)
    built = Client(base_url=_BASE, auth=_RebuildsFromSent(), http=HttpOptions(transport=fake), middleware=[_Traces()])

    await built.get("x", expect=nothing)

    assert [call.headers.get("authorization") for call in fake.calls] == [None, "Digest answer"]
