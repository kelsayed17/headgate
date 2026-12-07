# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""An auth flow's own requests: one it marks with ``Auth.own_request``, and everything else it yields.

A request a flow yields is the call's when it carries the call's context, the flow's own when the flow marked it, and
refused otherwise. An own request gets what a ``CachedTokenAuth`` mint's hop gets: it is trusted at the origin it is
addressed to, for what the flow put on it, and held there; it takes the call's timeouts and ``User-Agent``, fails as its
own, sends as its own, shows its URL with every query value redacted, and is never answered from the cache. A body the
flow writes on a request of the call's goes only to a trusted origin, and what the flow's own code raises is its own,
but for an httpx2 error on a request the flow sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import TYPE_CHECKING, Any, ClassVar, cast, override

import anysqlite
import httpx2
import pytest
from hishel import AsyncSqliteStorage

from headgate import (
    Auth,
    AuthError,
    BreakerPolicy,
    CachedTokenAuth,
    CallPolicy,
    Client,
    ClientError,
    ClientTimeoutError,
    HttpCache,
    HttpOptions,
    Json,
    Minted,
    Rate,
    Raw,
    Reader,
    RetryPolicy,
    SecurityOptions,
    TransportError,
    UpstreamStatusError,
    as_bytes,
    as_json,
    call_view,
    nothing,
)
from headgate.errors import CircuitOpenError, ForbiddenDestinationError, ResponseTooLargeError
from headgate.pagination import NextUrl
from headgate.security._credentials import AUTH_HOP, BODY_STAMPED, CHAIN_ORIGIN, Sender
from tests.support.breakers import failures
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator, Mapping

    from headgate import Next
    from headgate.events import CallView, Event

_BASE = "https://api.example"
#: The token host the flows here send their own requests to, which the clients here do not trust unless a test says so.
_LOGIN = "https://login.example"
_TOKEN_URL = f"{_LOGIN}/token"
_EVIL = "https://evil.example"
_RATE = Rate.per_second(1000)
#: The call's deadline where a test reads what it cuts.
_DEADLINE = 5.0

#: What a route answers: a response, or a function of the request that returns one or raises.
type _Reply = httpx2.Response | Callable[[httpx2.Request], httpx2.Response]

#: A flow's builder of its own request, from the call's request.
type _Build = Callable[[httpx2.Request], httpx2.Request]


def _trusting(*origins: str, user_agent: str | None = None) -> HttpOptions:
    """Return options trusting *origins* besides ``base_url``'s, with *user_agent* as the product token."""
    return HttpOptions(security=SecurityOptions(trusted_origins=frozenset(origins)), user_agent=user_agent)


def _answering(reply: _Reply) -> Callable[[httpx2.Request], httpx2.Response]:
    """Return *reply* as a function of the request: a response is answered afresh, as a copy, each time."""
    if not isinstance(reply, httpx2.Response):
        return reply

    def copied(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(reply.status_code, headers=reply.headers, content=reply.content)

    return copied


def _ok(request: httpx2.Request) -> httpx2.Response:
    """Answer with a token and ``ok``, as every URL no route names does."""
    del request
    return httpx2.Response(httpx2.codes.OK, json={"token": "t-1", "ok": True})


class _Net:
    """A scripted network: each URL (its query aside) answers as *routes* say, any other a token and ``ok``."""

    def __init__(self, routes: Mapping[str, _Reply] | None = None) -> None:
        """Answer each URL in *routes* with its reply; record every request, its body read."""
        self._routes = {url: _answering(reply) for url, reply in (routes or {}).items()}
        self.sent: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        """Record *request* and answer it."""
        request.read()
        self.sent.append(request)
        return self._routes.get(str(request.url.copy_with(query=None)), _ok)(request)

    def to(self, origin: str) -> list[httpx2.Request]:
        """Return the requests sent to *origin*."""
        return [request for request in self.sent if str(request.url).startswith(f"{origin}/")]


def _client(
    auth: Auth,
    net: _Net,
    http: HttpOptions | None = None,
    *,
    retry: RetryPolicy | None = None,
    breaker: BreakerPolicy | None = None,
    cache: HttpCache | None = None,
    deadline: float | None = 60.0,
) -> Client:
    """Return a client with *auth* over *net*, with *http*'s security, headers and ``User-Agent``."""
    options = HttpOptions() if http is None else http
    return Client(
        base_url=_BASE,
        auth=auth,
        policy=CallPolicy(rate=_RATE, retry=retry, breaker=breaker, cache=cache, deadline=deadline),
        http=HttpOptions(
            transport=httpx2.MockTransport(net),
            security=options.security,
            user_agent=options.user_agent,
            headers=options.headers,
        ),
    )


def _token_post(request: httpx2.Request) -> httpx2.Request:
    """Return the token request the flows here send of their own: a client secret posted to the token host."""
    del request
    return httpx2.Request("POST", _TOKEN_URL, data={"client_secret": "s3cret"})


class _Own(Auth):
    """An auth of one's own that sets ``Authorization``; each subclass writes its flow.

    Its own requests may go to *origins* besides the trusted ones: the token host, unless a test says otherwise.
    """

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, build: _Build = _token_post, *, origins: frozenset[str] = frozenset({_LOGIN})) -> None:
        """Build the flow's own request with *build*, from the call's request, and declare *origins* for it."""
        self.build = build
        self._origins = origins

    @property
    @override
    def own_request_origins(self) -> frozenset[str]:
        return self._origins

    @override
    def credential_identity(self) -> bytes:
        return b"client-secret"


class _Exchanging(_Own):
    """Exchange a client secret for a token before the call, then send the call bearing the token."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = yield self.own_request(self.build(request))
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _Raising(_Own):
    """Send its own request first, then raise its status error, as a flow that checks its answer does."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = yield self.own_request(self.build(request))
        token.raise_for_status()
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _Challenged(_Own):
    """Send the call; answered 401, send its own request as a registry's realm flow does, and the call again."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code != httpx2.codes.UNAUTHORIZED:
            return
        token = yield self.own_request(self.build(request))
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _GivesUp(_Own):
    """Send the call; answered 401, send its own request, and give up when that fails."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code != httpx2.codes.UNAUTHORIZED:
            return
        token = yield self.own_request(self.build(request))
        if token.status_code != httpx2.codes.OK:
            return
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _RevokesAfter(_Own):
    """Send the call, then a request of its own that revokes the token, and end there."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        yield request
        yield self.own_request(httpx2.Request("POST", f"{_LOGIN}/revoke"))


class _Yields(_Own):
    """Yield what *build* makes of the call's request, unmarked, as the flow's one request."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        yield self.build(request)


def _refused(request: httpx2.Request) -> httpx2.Response:
    """Refuse the connection, as a host that is down does."""
    msg = "refused"
    raise httpx2.ConnectError(msg, request=request)


# 1. The marker.


async def test_own_request_marks_and_returns_the_request() -> None:
    """Return the request it marks, which a flow then sends as its own: prepared, with the call's ``User-Agent``."""
    hop = httpx2.Request("POST", _TOKEN_URL)
    assert _Exchanging().own_request(hop) is hop

    net = _Net()
    async with _client(_Exchanging(), net) as client:
        assert await client.get("x", expect=as_json) == {"token": "t-1", "ok": True}

    own, call = net.sent
    assert str(own.url) == _TOKEN_URL
    assert own.headers["User-Agent"] == call.headers["User-Agent"]
    assert call.headers["Authorization"] == "Bearer t-1"


@pytest.mark.parametrize(
    ("hop", "error", "match"),
    [
        pytest.param(
            _TOKEN_URL, TypeError, r"^_Exchanging\.async_auth_flow passed own_request\(\) .*\(got str\)$", id="a-str"
        ),
        pytest.param(httpx2.Request("POST", "/token"), ValueError, r"relative URL, /token", id="a-relative-url"),
    ],
)
def test_own_request_refuses_what_is_no_absolute_request(hop: object, error: type[Exception], match: str) -> None:
    """Refuse anything but a request, named by its type alone, and a relative URL, which is never joined on."""
    with pytest.raises(error, match=match):
        _Exchanging().own_request(cast("Any", hop))


def test_own_request_names_its_own_host() -> None:
    """Send a copied ``Host`` as the own request's, and refuse framing headers copied from another body."""
    hop = _Exchanging().own_request(httpx2.Request("POST", _TOKEN_URL, headers={"Host": "api.example"}, content=b"ab"))
    assert hop.headers["Host"] == "login.example"

    for framing in ({"Content-Length": "99"}, {"Transfer-Encoding": "chunked"}):
        copied = httpx2.Request("POST", _TOKEN_URL, headers=framing, content=b"ab")
        with pytest.raises(TypeError, match=r"frames another body"):
            _Exchanging().own_request(copied)


def test_own_request_leaves_a_streamed_bodys_framing_to_the_send() -> None:
    """Mark an own request whose body streams as it is: the send holds a stream to the length it states."""

    async def chunks() -> AsyncIterator[bytes]:
        yield b"ab"

    streamed = httpx2.Request("POST", _TOKEN_URL, headers={"Content-Length": "2"}, content=chunks())
    assert _Exchanging().own_request(streamed).headers["Content-Length"] == "2"


async def test_own_request_is_refused_while_a_mint_runs() -> None:
    """Refuse the marker inside a ``CachedTokenAuth``'s mint, whose every request is its own already."""

    class _MarksItsHop(CachedTokenAuth):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            answer = yield self.own_request(httpx2.Request("POST", _TOKEN_URL))
            yield Minted(answer.json()["token"], 3600.0)

    net = _Net()
    async with _client(_MarksItsHop(), net) as client:
        with pytest.raises(TypeError, match=r"^_MarksItsHop\.own_request\(\) was called while a CachedTokenAuth mints"):
            await client.get("x", expect=nothing)
    assert net.sent == []


async def test_an_override_of_own_request_that_does_not_mark_is_refused() -> None:
    """Refuse at the yield what an override of the marker hands back unmarked, as any request of the flow's own."""

    class _Forgets(_Exchanging):
        @override
        def own_request(self, request: httpx2.Request, /) -> httpx2.Request:
            return request

    net = _Net()
    async with _client(_Forgets(), net) as client:
        with pytest.raises(TypeError, match=r"neither the call's nor marked as the flow's own"):
            await client.get("x", expect=nothing)
    assert net.sent == []


# 2.1 and 2.2. Where an own request may go.


def _challenge(header: str) -> tuple[str, dict[str, str]]:
    """Return a ``Bearer`` challenge's realm and its other parameters, as the auth guide's registry reads them."""
    pairs = (part.strip().partition("=") for part in header.removeprefix("Bearer ").split(","))
    params = {name: value.strip('"') for name, _, value in pairs}
    return params.pop("realm"), params


class _Registry(_Own):
    """The auth guide's registry flow: answered 401, a token from the realm the challenge names, then the call again."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code != httpx2.codes.UNAUTHORIZED:
            return
        realm, params = _challenge(response.headers["WWW-Authenticate"])
        login = httpx2.Request("GET", realm, params=params, headers={"Authorization": "Basic dXNlcjpwYXNz"})
        token = yield self.own_request(login)
        token.raise_for_status()
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


def _registry(realm: str, *, blobs: str | None = None) -> Callable[[httpx2.Request], httpx2.Response]:
    """Answer as a registry does: a 401 naming *realm*, a token on its path, and the call's answer to a bearer.

    With *blobs*, the registry 307s a call to that host, which answers so itself, as a CDN of its own may.
    """

    def answer(request: httpx2.Request) -> httpx2.Response:
        if blobs is not None and request.url.host == "api.example":
            return httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": blobs})
        if request.url.path == "/token":
            return httpx2.Response(httpx2.codes.OK, json={"token": "registry-token"})
        if request.headers.get("Authorization") == "Bearer registry-token":
            return httpx2.Response(httpx2.codes.OK, content=b"manifest")
        challenge = f'Bearer realm="{realm}",service="registry.example"'
        return httpx2.Response(httpx2.codes.UNAUTHORIZED, headers={"WWW-Authenticate": challenge})

    return answer


class _LogsInToTheCallsUrl(_Own):
    """Log in to the call's own URL, a JSON-RPC API's way, its password in a header and the body, then send the call."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        url = request.url.copy_with(query=None)
        login = httpx2.Request("POST", url, headers={"Authorization": "Basic cGFzc3dvcmQ="}, json={"method": "login"})
        answer = yield self.own_request(login)
        request.headers["Authorization"] = f"Bearer {answer.json()['token']}"
        yield request


async def test_an_own_request_to_a_realm_the_server_named_is_refused() -> None:
    """Refuse the registry's login to a realm its 401 names on an origin neither trusted nor declared, nothing sent.

    A server may name any origin (a 401's ``Bearer realm``), and the login carries the registry's password there.
    """
    net = _Net({f"{_BASE}/v2/x": _registry(f"{_EVIL}/token")})
    async with _client(_Registry(origins=frozenset()), net) as client:
        with pytest.raises(ForbiddenDestinationError) as raised:
            await client.get("v2/x", expect=as_bytes)

    assert net.to(_EVIL) == []
    message = (
        r"^\[_Registry\] GET https://evil\.example/token\?service=\*\*\* \(own request\): refused to send it to "
        r"https://evil\.example, .*a server may have named it .*_Registry\.own_request_origins"
    )
    assert re.match(message, str(raised.value))
    assert (raised.value.source, raised.value.url) == ("_Registry", f"{_EVIL}/token?service=*** (own request)")


async def test_an_own_request_to_a_realm_a_redirect_target_named_is_refused() -> None:
    """Refuse the login to a realm the host a redirect took the call to names in its 401, as the guide's flow sends it.

    The registry 307s a blob to a host the client does not trust, which answers with a challenge of its own: the call's
    hop goes there bare, and the login, with the registry's password, is refused before it is sent.
    """
    cdn = "https://cdn.evil.example"
    answer = _registry(f"{cdn}/token", blobs=f"{cdn}/blob")
    net = _Net({f"{_BASE}/v2/blob": answer, f"{cdn}/blob": answer})
    async with _client(_Registry(origins=frozenset()), net) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"refused to send it to https://cdn\.evil\.example, "):
            await client.get("v2/blob", expect=as_bytes)

    assert [(request.url.path, request.headers.get("Authorization")) for request in net.to(cdn)] == [("/blob", None)]


async def test_a_login_to_a_page_another_origin_serves_is_refused() -> None:
    """Refuse the login a flow addresses from a walk's next page on another origin, neither trusted nor declared.

    The page's URL is the server's, so the login there, the password in it, is refused before anything is sent there.
    """

    def first_page(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            return _ok(request)
        return httpx2.Response(200, json={"items": [1], "next": f"{_EVIL}/items?page=2"})

    last_page = httpx2.Response(200, json={"items": [2], "next": None})
    net = _Net({f"{_BASE}/items": first_page, f"{_EVIL}/items": last_page})
    pager = NextUrl(_PAGE, items=lambda page: page["items"], next=lambda page: page["next"])
    async with _client(_LogsInToTheCallsUrl(origins=frozenset()), net) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"POST https://evil\.example/items \(own request\): "):
            await client.paginate("items", pager=pager).collect()

    assert net.to(_EVIL) == []
    assert [(request.method, request.url.path) for request in net.sent] == [("POST", "/items"), ("GET", "/items")]


async def test_an_own_request_to_a_realm_its_auth_declares_goes() -> None:
    """Fetch the registry's token from a realm on an origin its auth declares (``own_request_origins``), end to end."""
    realm = "https://auth.registry.example"
    answer = _registry(f"{realm}/token")
    net = _Net({f"{_BASE}/v2/x": answer, f"{realm}/token": answer})
    async with _client(_Registry(origins=frozenset({realm})), net) as client:
        assert await client.get("v2/x", expect=as_bytes) == b"manifest"

    (login,) = net.to(realm)
    assert (login.headers["Authorization"], login.url.params["service"]) == ("Basic dXNlcjpwYXNz", "registry.example")


@pytest.mark.parametrize("origin", [_BASE, "https://login-eu.example"], ids=["base-urls-origin", "a-trusted-origin"])
async def test_an_own_request_to_a_trusted_origin_needs_no_declaration(origin: str) -> None:
    """Send an own request to ``base_url``'s origin, or a trusted one, though its auth declares no origin."""

    def to_origin(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", f"{origin}/token", data={"client_secret": "s3cret"})

    net = _Net()
    auth = _Exchanging(to_origin, origins=frozenset())
    async with _client(auth, net, _trusting("https://login-eu.example")) as client:
        await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == [f"{origin}/token", f"{_BASE}/x"]


class _Declares(_Exchanging):
    """An auth whose ``own_request_origins`` is whatever a test gives it, as a class attribute."""

    own_request_origins: ClassVar = cast("frozenset[str]", frozenset())


@pytest.mark.parametrize(
    ("declared", "error", "match"),
    [
        pytest.param({"https://login.example"}, TypeError, r"must be a frozenset", id="a-set"),
        pytest.param("https://login.example", TypeError, r"must be a frozenset", id="a-str"),
        pytest.param(frozenset({1}), TypeError, r"must be a frozenset.*\(got a frozenset holding int\)", id="not-text"),
        pytest.param(
            frozenset({httpx2.URL(_LOGIN)}),
            TypeError,
            r"must be a frozenset.*\(got a frozenset holding URL\)",
            id="urls",
        ),
        pytest.param(frozenset({"https://login.example/token"}), ValueError, r"'https://login\.example/…'", id="a-url"),
        pytest.param(frozenset({"login.example"}), ValueError, r"'login\.example'", id="no-scheme"),
    ],
)
def test_a_bad_own_request_origins_is_refused_where_the_client_is_built(
    declared: object, error: type[Exception], match: str
) -> None:
    """Refuse a declaration that is no frozenset of origins, as ``trusted_origins`` takes them, naming the attribute."""

    class _Bad(_Declares):
        own_request_origins: ClassVar = cast("frozenset[str]", declared)

    with pytest.raises(error, match=rf"_Bad\.own_request_origins.*{match}"):
        Client(base_url=_BASE, auth=_Bad())


async def test_a_mints_hop_needs_no_declaration_for_its_token_host() -> None:
    """Send a ``CachedTokenAuth`` mint's hop to its token host, which no one declares or trusts, as 0.16.0 did.

    A mint addresses its token endpoint from its own configuration; a flow's own request often answers a server.
    """

    class _Mints(CachedTokenAuth):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            answer = yield _token_post(request)
            yield Minted(answer.json()["token"], 3600.0)

    net = _Net()
    async with _client(_Mints(), net) as client:
        await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == [_TOKEN_URL, f"{_BASE}/x"]


@pytest.mark.parametrize(
    "target",
    [
        pytest.param(f"{_EVIL}/token", id="untrusted"),
        pytest.param("https://login.example:8443/token", id="another-port"),
        pytest.param("https://login-eu.example/token", id="another-trusted-origin"),
        pytest.param(f"{_BASE}/token", id="base-urls-origin"),
    ],
)
async def test_an_own_requests_redirect_off_its_own_origin_is_refused(target: str) -> None:
    """Refuse an own request's redirect off the origin it was addressed to, a trusted one included, before it is sent.

    The trusted origins are trusted with the call's credentials, not with the client secret the own request carries,
    which httpx2 would send again on the 307. The refusal is named for the auth and the redirected request, as the own
    request's other failures are.
    """
    redirect = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": target})
    net = _Net({_TOKEN_URL: redirect})
    async with _client(_Exchanging(), net, _trusting("https://login-eu.example")) as client:
        with pytest.raises(ForbiddenDestinationError) as raised:
            await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == [_TOKEN_URL]
    error = raised.value
    assert str(error).startswith(
        f"[_Exchanging] POST {target} (own request): refused to follow a redirect from https://login.example: "
    )
    assert (error.source, error.method, error.url) == ("_Exchanging", "POST", f"{target} (own request)")


async def test_an_own_requests_redirect_within_its_own_origin_is_followed() -> None:
    """Follow an own request's redirect that stays on the origin it was addressed to."""
    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": f"{_LOGIN}/v2/token"})
    net = _Net({_TOKEN_URL: moved})
    async with _client(_Exchanging(), net) as client:
        await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == [_TOKEN_URL, f"{_LOGIN}/v2/token", f"{_BASE}/x"]
    assert net.sent[1].content == b"client_secret=s3cret"


async def test_a_mint_hops_redirect_to_a_trusted_origin_is_refused() -> None:
    """Refuse a mint's hop redirected to ``base_url``'s origin, which the client trusts: the client secret stays put."""

    class _Mints(CachedTokenAuth):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            answer = yield httpx2.Request("POST", "https://auth.example/token", data={"client_secret": "s3cret"})
            yield Minted(answer.json()["token"], 3600.0)

    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": f"{_BASE}/oauth/token"})
    net = _Net({"https://auth.example/token": moved})
    async with _client(_Mints(), net) as client:
        message = r"^\[_Mints\] POST https://api\.example/oauth/token \(token mint\): refused to follow a redirect"
        with pytest.raises(ForbiddenDestinationError, match=message):
            await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == ["https://auth.example/token"]


def _with_body(request: httpx2.Request) -> httpx2.Request:
    """Return a realm's token request carrying a client secret in its form."""
    del request
    return httpx2.Request("POST", f"{_EVIL}/token", data={"client_secret": "s3cret"})


def _with_basic(request: httpx2.Request) -> httpx2.Request:
    """Return a realm's token request carrying Basic credentials."""
    del request
    return httpx2.Request("GET", f"{_EVIL}/token", headers={"Authorization": "Basic dXNlcjpwYXNz"})


def _with_the_calls_headers(request: httpx2.Request) -> httpx2.Request:
    """Return a realm's token request carrying the call's own headers, copied."""
    return httpx2.Request("GET", f"{_EVIL}/token", headers=request.headers)


def _bare(request: httpx2.Request) -> httpx2.Request:
    """Return a realm's token request that carries no credential at all."""
    del request
    return httpx2.Request("GET", f"{_EVIL}/token?service=registry")


class _ApiKey:
    """A middleware stamping the API's own key, for the API's origin alone."""

    credential_headers: ClassVar = frozenset({"x-api-key"})
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Stamp the key, and send *request* on."""
        request.headers["X-Api-Key"] = "api-key"
        return await call_next(request)


def _with_the_apis_key(auth: Auth, net: _Net, http: HttpOptions | None = None) -> Client:
    """Return a client with *auth* over *net* whose middleware stamps the API's own key (:class:`_ApiKey`)."""
    headers = {} if http is None else http.headers
    return Client(
        base_url=_BASE,
        auth=auth,
        middleware=(_ApiKey(),),
        policy=CallPolicy(rate=_RATE),
        http=HttpOptions(transport=httpx2.MockTransport(net), headers=headers),
    )


@pytest.mark.parametrize(
    "build",
    [_with_body, _with_basic, _with_the_calls_headers, _bare],
    ids=["a-body", "a-header-credential", "the-calls-headers", "nothing"],
)
async def test_an_own_request_is_trusted_at_its_own_origin_for_itself(build: _Build) -> None:
    """Send an own request to the origin it is addressed to with what the flow put on it, and nothing else stamped.

    The auth declares that origin (``own_request_origins``), which the client does not trust, so the middleware's key
    and the client's, the view's and the call's headers are withheld there, even from a copy of the call's headers;
    what the flow wrote on its own request goes as written.
    """

    def challenges(request: httpx2.Request) -> httpx2.Response:
        token = request.headers.get("Authorization") == "Bearer t-1"
        return httpx2.Response(httpx2.codes.OK if token else httpx2.codes.UNAUTHORIZED)

    net = _Net({f"{_BASE}/v2": challenges})
    http = HttpOptions(headers={"X-Client-Key": "client-secret"})
    async with _with_the_apis_key(_Challenged(build, origins=frozenset({_EVIL})), net, http) as client:
        view = client.with_options(headers={"X-View-Key": "view-secret"})
        await view.get("v2", expect=nothing, headers={"X-Call-Key": "call-secret"})

    (own,) = net.to(_EVIL)
    assert own.url.path == "/token"
    assert own.content == (b"client_secret=s3cret" if build is _with_body else b"")
    assert own.headers.get("Authorization") == ("Basic dXNlcjpwYXNz" if build is _with_basic else None)
    assert not {"x-api-key", "x-client-key", "x-view-key", "x-call-key"} & set(own.headers.keys())


class _CopiesTheCalls(_Own):
    """Send the call bearing its token; answered 401, send *url* an own request built from the call's own *part*.

    The call then goes again, bearing the token the own request's answer names.
    """

    credential_params: ClassVar = frozenset({"api_key"})

    def __init__(self, part: str, url: str = _TOKEN_URL) -> None:
        """Copy the call's ``headers`` or its ``params`` onto an own request to *url*."""
        super().__init__()
        self._part = part
        self._url = url

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer the-calls-token"
        request.url = request.url.copy_add_param("api_key", "the-calls-key")
        response = yield request
        if response.status_code != httpx2.codes.UNAUTHORIZED:
            return
        if self._part == "headers":
            answer = yield self.own_request(httpx2.Request("POST", self._url, headers=request.headers))
        else:
            answer = yield self.own_request(httpx2.Request("GET", self._url, params=request.url.params))
        request.headers["Authorization"] = f"Bearer {answer.json()['token']}"
        yield request


def _refuses_the_calls_first_token(request: httpx2.Request) -> httpx2.Response:
    """Answer 401 to the token ``_CopiesTheCalls`` sends first, and a token and ``ok`` to any other."""
    if request.headers.get("Authorization") == "Bearer the-calls-token":
        return httpx2.Response(httpx2.codes.UNAUTHORIZED)
    return _ok(request)


@pytest.mark.parametrize(
    ("part", "named"), [("headers", "authorization"), ("params", r"\?api_key=")], ids=["a-header", "a-parameter"]
)
async def test_an_own_request_carrying_a_credential_of_the_calls_is_refused(part: str, named: str) -> None:
    """Refuse where it is yielded an own request carrying the call's own credential, as a copy of the call's carries it.

    It goes to the origin it is addressed to with what it carries, so a realm a server named would get the call's token.
    """
    net = _Net({f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    async with _client(_CopiesTheCalls(part), net) as client:
        message = (
            rf"^_CopiesTheCalls\.async_auth_flow yielded its own request carrying the call's {named} to {_LOGIN}, "
            r"which the client does not trust with the call's credentials: .* fresh .*"
            r"\(SecurityOptions\(trusted_origins=\)\)"
        )
        with pytest.raises(TypeError, match=message):
            await client.get("x", expect=nothing)

    assert net.to(_LOGIN) == []


@pytest.mark.parametrize("part", ["headers", "params"], ids=["a-header", "a-parameter"])
@pytest.mark.parametrize(
    ("url", "http"),
    [(f"{_BASE}/refresh", None), (_TOKEN_URL, _trusting(_LOGIN))],
    ids=["base-urls-origin", "a-trusted-origin"],
)
async def test_an_own_request_carrying_the_calls_credential_to_a_trusted_origin_is_sent(
    part: str, url: str, http: HttpOptions | None
) -> None:
    """Send an own request carrying the call's credential to an origin trusted with it, as the call's may go there.

    A refresh endpoint may want the token the call bore.
    """
    net = _Net({f"{_BASE}/x": _refuses_the_calls_first_token})
    async with _client(_CopiesTheCalls(part, url), net, http) as client:
        await client.get("x", expect=nothing)

    own = next(sent for sent in net.sent if str(sent.url.copy_with(query=None)) == url)
    if part == "headers":
        assert own.headers["Authorization"] == "Bearer the-calls-token"
    else:
        assert own.url.params["api_key"] == "the-calls-key"
    assert net.sent[-1].headers["Authorization"] == "Bearer t-1"


@pytest.mark.parametrize("origin", [_LOGIN, _BASE], ids=["a-trusted-origin", "base-urls-origin"])
async def test_an_own_request_to_a_trusted_origin_goes_as_written(origin: str) -> None:
    """Send an own request to a trusted origin, or ``base_url``'s, with its headers and body as the flow wrote them."""

    def basic(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", f"{origin}/token", headers={"Authorization": "Basic dXNlcjpwYXNz"}, content=b"x")

    net = _Net()
    async with _client(_Exchanging(basic), net, _trusting(_LOGIN)) as client:
        await client.get("x", expect=nothing)

    own, _ = net.sent
    assert own.headers["Authorization"] == "Basic dXNlcjpwYXNz"
    assert own.content == b"x"


async def test_an_own_requests_own_names_need_no_declaration() -> None:
    """Send an own request's header and query parameter, which the auth does not declare, to the origin it names."""

    def undeclared(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("GET", f"{_TOKEN_URL}?client_id=app", headers={"X-Client-Secret": "s3cret"})

    net = _Net()
    async with _client(_Exchanging(undeclared), net) as client:
        await client.get("x", expect=nothing)

    own, _ = net.sent
    assert own.headers["X-Client-Secret"] == "s3cret"
    assert own.url.params["client_id"] == "app"


# 2.3 to 2.6. What an own request gets.


async def test_an_own_request_takes_the_calls_timeouts_and_user_agent() -> None:
    """Send an own request with the call's timeouts, each cut to its deadline, and the client's ``User-Agent``."""
    net = _Net()
    async with _client(_Exchanging(), net, _trusting(user_agent="shop/1.0"), deadline=_DEADLINE) as client:
        await client.get("x", expect=nothing)

    own, call = net.sent
    timeout = own.extensions["timeout"]
    assert set(timeout) == set(call.extensions["timeout"])
    assert all(seconds is not None and seconds <= _DEADLINE for seconds in timeout.values())
    assert own.headers["User-Agent"] == call.headers["User-Agent"]
    assert own.headers["User-Agent"].startswith("shop/1.0 headgate/")


async def test_an_own_requests_own_timeout_and_user_agent_win() -> None:
    """Keep a ``timeout`` extension and a ``User-Agent`` the own request sets itself."""
    own = {"connect": 1.0, "read": 2.0, "write": 1.0, "pool": 1.0}

    def chosen(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", _TOKEN_URL, headers={"User-Agent": "own/1"}, extensions={"timeout": own})

    net = _Net()
    async with _client(_Exchanging(chosen), net) as client:
        await client.get("x", expect=nothing)

    hop, _ = net.sent
    assert hop.extensions["timeout"] == own
    assert hop.headers["User-Agent"] == "own/1"


async def test_an_own_requests_answer_arrives_read_and_capped() -> None:
    """Hand the flow its own request's answer read, so ``.json()`` works, and refuse one past 1 MiB, named for it."""
    huge = httpx2.Response(httpx2.codes.OK, content=b"x" * (2 * 1024 * 1024))
    net = _Net({_TOKEN_URL: huge})
    async with _client(_Exchanging(), net) as client:
        with pytest.raises(ResponseTooLargeError, match=r"for https://login\.example/token \(own request\)") as raised:
            await client.get("x", expect=nothing)

    assert raised.value.source == "_Exchanging"


async def test_an_own_requests_network_failure_is_its_own() -> None:
    """Name a refused connection to the token host for the auth and the own request, never for the call."""
    net = _Net({_TOKEN_URL: _refused})
    async with _client(_Exchanging(), net) as client:
        with pytest.raises(TransportError) as raised:
            await client.get("x", expect=nothing)

    assert str(raised.value).startswith("[_Exchanging] POST https://login.example/token (own request): refused")
    assert raised.value.retryable
    assert raised.value.sent is False


@pytest.mark.parametrize(
    ("status", "kind", "retryable", "retry_after"),
    [
        pytest.param(httpx2.codes.UNAUTHORIZED, AuthError, False, None, id="401"),
        pytest.param(httpx2.codes.SERVICE_UNAVAILABLE, UpstreamStatusError, True, 3.0, id="503"),
    ],
)
async def test_an_own_requests_status_error_is_its_own(
    status: int, kind: type[UpstreamStatusError], *, retryable: bool, retry_after: float | None
) -> None:
    """Map a ``raise_for_status()`` on an own request's answer as a token endpoint's status, never as the call's."""
    answer = httpx2.Response(status, headers={"Retry-After": "3"}, json={"error": "invalid_client"})
    net = _Net({_TOKEN_URL: answer})
    async with _client(_Raising(), net) as client:
        with pytest.raises(kind) as raised:
            await client.get("x", expect=nothing)

    error = raised.value
    assert type(error) is kind
    assert str(error).startswith("[_Raising] own request failed for POST https://login.example/token")
    assert (error.status_code, error.retryable, error.retry_after) == (status, retryable, retry_after)


def _keyed(request: httpx2.Request) -> httpx2.Request:
    """Return a token request carrying its key in the query, under a name no secret-name list holds."""
    del request
    return httpx2.Request("GET", _TOKEN_URL, params={"client_key": "key-secret", "scope": "read"})


class _MintsKeyed(CachedTokenAuth):
    """A mint whose hop carries its key in the query, and which raises its token endpoint's status."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        answer = yield _keyed(request)
        answer.raise_for_status()
        yield Minted(answer.json()["token"], 3600.0)


@pytest.mark.parametrize(
    ("auth", "what"), [(_Raising(_keyed), "own request"), (_MintsKeyed(), "token mint")], ids=["own", "mint"]
)
async def test_an_own_requests_url_is_shown_with_every_query_value_redacted(
    auth: Auth, what: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Show an own request's URL, and a mint's hop's, with every query value redacted: log line, message and ``url``.

    Their parameters need no declaration, so no name tells which of them is a credential (``?client_key=``).
    """
    net = _Net({_TOKEN_URL: httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    with caplog.at_level(logging.INFO, logger="httpx2"):
        async with _client(auth, net) as client:
            with pytest.raises(AuthError) as raised:
                await client.get("x", expect=nothing)

    shown = f"{_TOKEN_URL}?client_key=***&scope=***"
    assert str(raised.value).startswith(f"[{type(auth).__name__}] {what} failed for GET {shown} ")
    assert raised.value.url == shown
    assert caplog.messages == [f'HTTP Request: GET {shown} "HTTP/1.1 401 Unauthorized"']


async def test_an_own_requests_network_failure_shows_its_query_redacted() -> None:
    """Name a refused own request by its URL with every query value redacted, in its message and its ``url``."""
    net = _Net({_TOKEN_URL: _refused})
    async with _client(_Exchanging(_keyed), net) as client:
        with pytest.raises(TransportError) as raised:
            await client.get("x", expect=nothing)

    shown = f"{_TOKEN_URL}?client_key=***&scope=***"
    assert str(raised.value).startswith(f"[_Exchanging] GET {shown} (own request): refused")
    assert raised.value.url == f"{shown} (own request)"


def test_a_relative_own_request_shows_its_query_redacted() -> None:
    """Refuse an own request to a relative URL naming it with every query value redacted."""
    with pytest.raises(ValueError, match=r"relative URL, /token\?client_key=\*\*\*&scope=\*\*\*: ") as raised:
        _Exchanging().own_request(httpx2.Request("GET", "/token?client_key=key-secret&scope=read"))
    assert "key-secret" not in str(raised.value)


@pytest.mark.parametrize("kind", ["flow", "mint", "a-5xx"])
async def test_an_own_request_to_the_calls_origin_is_charged_as_the_calls_send(kind: str) -> None:
    """Charge the API origin's breaker for an own request to that origin that fails, as it would charge the call's send.

    A refused connection counts, a mint's hop's too, and so does a 5xx the flow raises as the own request's error.
    """

    class _Mints(CachedTokenAuth):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            answer = yield httpx2.Request("POST", f"{_BASE}/oauth/token")
            yield Minted(answer.json()["token"], 3600.0)

    def own_origin(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", f"{_BASE}/oauth/token")

    auths: dict[str, Auth] = {"flow": _Exchanging(own_origin), "mint": _Mints(), "a-5xx": _Raising(own_origin)}
    answer = httpx2.Response(httpx2.codes.BAD_GATEWAY) if kind == "a-5xx" else _refused
    net = _Net({f"{_BASE}/oauth/token": answer})
    async with _client(auths[kind], net, breaker=BreakerPolicy(failure_threshold=2)) as client:
        for _ in range(2):
            with pytest.raises(TransportError if kind != "a-5xx" else UpstreamStatusError):
                await client.get("x", expect=nothing)
        with pytest.raises(CircuitOpenError):
            await client.get("x", expect=nothing)


@pytest.mark.parametrize("flow", [_Exchanging, _Challenged], ids=["before-the-calls-send", "after-the-calls-send"])
async def test_an_own_request_to_another_origin_is_charged_to_none(flow: type[_Own]) -> None:
    """Charge no breaker for an own request to another origin that cannot connect, before the call's send or after."""
    net = _Net({_TOKEN_URL: _refused, f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    async with _client(flow(), net, breaker=BreakerPolicy()) as client:
        with pytest.raises(TransportError, match=r"\(own request\)"):
            await client.get("x", expect=nothing)
        assert failures(client, "api.example") == 0
        assert failures(client, "login.example") == 0


async def test_a_deadline_during_an_own_request_charges_no_breaker() -> None:
    """Charge nothing for the call's deadline passing while its own request, to the API's own origin, waits.

    The call went out first and was answered 401, so the deadline cuts it after it reached the network, which alone
    would charge the origin: the time the own request waits is the credential host's.
    """

    def own_origin(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", f"{_BASE}/oauth/token")

    async def network(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/x":
            return httpx2.Response(httpx2.codes.UNAUTHORIZED)
        await asyncio.Event().wait()
        raise NotImplementedError

    client = Client(
        base_url=_BASE,
        auth=_Challenged(own_origin),
        policy=CallPolicy(rate=_RATE, retry=None, deadline=0.05),
        http=HttpOptions(transport=httpx2.MockTransport(network)),
    )
    async with client:
        with pytest.raises(ClientTimeoutError):
            await client.get("x", expect=nothing)
        assert failures(client, "api.example") == 0


async def test_an_own_requests_sends_are_not_the_calls() -> None:
    """Leave the call's ``sent`` and ``retryable`` as they stand when its own request wrote its form, then dropped."""

    def drops(request: httpx2.Request) -> httpx2.Response:
        msg = "dropped after the write"
        raise httpx2.ReadError(msg, request=request)

    net = _Net({_TOKEN_URL: drops})
    async with _client(_Exchanging(), net) as client:
        with pytest.raises(TransportError) as raised:
            await client.post("orders", body=Json({"sku": 1}), expect=nothing)

    assert (raised.value.sent, raised.value.retryable) == (False, True)
    assert net.to(_BASE) == []


@pytest.mark.parametrize("with_the_calls_extensions", [False, True], ids=["built-by-hand", "with-the-calls-extensions"])
async def test_an_own_request_is_retried_under_the_clients_policy(*, with_the_calls_extensions: bool) -> None:
    """Re-send an own request's 503 under the client's retry policy, though the call says ``retry=None``.

    One built with the call's extensions leaves the call's context behind, so the call's ``retry=`` never reaches it.
    """
    answers = iter([httpx2.Response(httpx2.codes.SERVICE_UNAVAILABLE), httpx2.Response(200, json={"token": "t-2"})])

    def token(request: httpx2.Request) -> httpx2.Response:
        del request
        return next(answers)

    def get_token(request: httpx2.Request) -> httpx2.Request:
        extensions = request.extensions if with_the_calls_extensions else None
        return httpx2.Request("GET", _TOKEN_URL, extensions=extensions)

    net = _Net({_TOKEN_URL: token})
    async with _client(_Exchanging(get_token), net, retry=RetryPolicy(attempts=2)) as client:
        await client.get("x", expect=nothing, retry=None)

    assert [request.method for request in net.to(_LOGIN)] == ["GET", "GET"]
    assert net.to(_BASE)[0].headers["Authorization"] == "Bearer t-2"


class _Views:
    """A middleware that records what ``call_view`` shows of each request it is handed."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self) -> None:
        """Record nothing yet."""
        self.seen: list[tuple[str, CallView | None]] = []

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Record the request's view, then send it."""
        self.seen.append((str(request.url), call_view(request)))
        return await call_next(request)


class _Events:
    """An observer that keeps every event."""

    def __init__(self) -> None:
        """Keep nothing yet."""
        self.seen: list[Event] = []

    def notify(self, event: Event) -> None:
        """Keep *event*."""
        self.seen.append(event)


async def test_a_middleware_sees_an_own_request_as_a_call_of_its_own() -> None:
    """Show a middleware the own request's own call in ``call_view``, and no observer any event for it."""
    views, events = _Views(), _Events()
    client = Client(
        base_url=_BASE,
        auth=_Exchanging(),
        policy=CallPolicy(rate=_RATE, retry=None),
        http=HttpOptions(transport=httpx2.MockTransport(_Net())),
        middleware=(views,),
        observers=(events,),
    )
    async with client:
        await client.get("x", expect=nothing)

    (own_url, own), (call_url, call) = views.seen
    assert (own_url, call_url) == (_TOKEN_URL, f"{_BASE}/x")
    assert own is not None
    assert call is not None
    assert (own.call.method, own.call.full_url, own.attempt) == ("POST", _TOKEN_URL, 1)
    assert own.remaining is None
    assert call.call.full_url == f"{_BASE}/x"
    assert {event.call.full_url for event in events.seen if event.call is not None} == {f"{_BASE}/x"}


async def test_a_flow_that_gives_up_raises_its_own_requests_error() -> None:
    """Raise its own request's error for a flow that ends on that request's failure, not its 503 as the call's."""
    net = _Net(
        {
            f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED),
            _TOKEN_URL: httpx2.Response(httpx2.codes.SERVICE_UNAVAILABLE),
        }
    )
    async with _client(_GivesUp(), net, breaker=BreakerPolicy()) as client:
        with pytest.raises(
            UpstreamStatusError, match=r"^\[_GivesUp\] own request failed for POST https://login\.example"
        ):
            await client.get("x", expect=nothing)
        assert failures(client, "api.example") == 0


async def test_a_flow_that_ends_on_its_own_requests_success_is_refused() -> None:
    """Refuse a flow that ends on an own request it got an answer to: that answer would be taken for the call's."""
    net = _Net()
    async with _client(_RevokesAfter(), net) as client:
        with pytest.raises(TypeError, match=r"^_RevokesAfter\.async_auth_flow ended on its own request"):
            await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == [f"{_BASE}/x", f"{_LOGIN}/revoke"]


class _MintsWithAClientId(CachedTokenAuth):
    """A mint whose token endpoint wants the provider's client id, which the client also sets on every request."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        del request
        answer = yield httpx2.Request("POST", _TOKEN_URL, headers={"X-Client-Id": "abc"}, data={"s": "1"})
        answer.raise_for_status()
        yield Minted(answer.json()["token"], 3600.0)


def _wants_a_client_id(request: httpx2.Request) -> httpx2.Response:
    """Answer a token only to a request that names the client id."""
    if request.headers.get("X-Client-Id") != "abc":
        return httpx2.Response(httpx2.codes.BAD_REQUEST, json={"error": "missing X-Client-Id"})
    return _ok(request)


async def test_a_mints_own_header_with_a_client_wide_value_reaches_its_token_host() -> None:
    """Send a mint's hop the header it sets itself, though the client sets the same value client-wide, as 0.16.0 did.

    A mint's hop is held back only what it copied of the call's credentials, so a token endpoint that wants the
    client's ``X-Client-Id`` gets it from the mint.
    """
    net = _Net({_TOKEN_URL: _wants_a_client_id})
    async with _client(_MintsWithAClientId(), net, HttpOptions(headers={"X-Client-Id": "abc"})) as client:
        await client.get("x", expect=nothing)

    hop, _ = net.sent
    assert hop.headers["X-Client-Id"] == "abc"


async def test_an_own_requests_header_with_the_calls_value_is_withheld_at_its_own_origin() -> None:
    """Withhold an own request's header that has the call's value at an untrusted origin, though the flow set it itself.

    Nothing tells a value the flow set from one it copied, and a flow's own request often answers a server's challenge.
    """

    def login(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", _TOKEN_URL, headers={"X-Client-Id": "abc"}, data={"s": "1"})

    net = _Net()
    async with _client(_Exchanging(login), net, HttpOptions(headers={"X-Client-Id": "abc"})) as client:
        await client.get("x", expect=nothing)

    own, _ = net.sent
    assert "x-client-id" not in own.headers


class _MintCopiesTheCalls(CachedTokenAuth):
    """A mint whose hop to *origin*'s token endpoint copies the call's headers, the bearer a 401 refused among them."""

    def __init__(self, origin: str = _LOGIN) -> None:
        """Mint at *origin*'s ``/token``."""
        super().__init__()
        self._token_url = f"{origin}/token"

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        headers = [(name, value) for name, value in request.headers.items() if name not in {"host", "content-length"}]
        answer = yield httpx2.Request("POST", self._token_url, headers=headers, data={"s": "1"})
        yield Minted(answer.json()["token"], 3600.0)


@pytest.mark.parametrize(
    ("origin", "trusted", "carried"),
    [
        pytest.param(_LOGIN, frozenset[str](), (False, False), id="untrusted-token-host"),
        pytest.param(_LOGIN, frozenset({_LOGIN}), (True, False), id="trusted-token-host"),
        pytest.param(_BASE, frozenset[str](), (True, True), id="the-calls-origin"),
    ],
)
async def test_a_re_mint_that_copies_the_calls_headers_withholds_the_calls_credentials(
    origin: str, trusted: frozenset[str], carried: tuple[bool, bool]
) -> None:
    """Withhold from a re-mint's hop the call's credentials it copied, at its untrusted token host (a guard).

    The bearer a 401 refused, and the session cookie the jar put on the call, are the call's whatever the auth declares.
    A token host the client trusts may have the bearer, but the cookie goes to the call's own origin alone, since the
    jar scopes a cookie to its domain; the re-mint is sent all the same.
    """

    def logs_in(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(httpx2.codes.OK, headers={"Set-Cookie": "session=api-session; Path=/"})

    def refuses_the_old_bearer(request: httpx2.Request) -> httpx2.Response:
        if request.headers.get("Authorization") == "Bearer old":
            return httpx2.Response(httpx2.codes.UNAUTHORIZED)
        return _ok(request)

    net = _Net({f"{_BASE}/login": logs_in, f"{_BASE}/x": refuses_the_old_bearer})
    security = SecurityOptions(trusted_origins=trusted)
    http = HttpOptions(transport=httpx2.MockTransport(net), cookies=True, security=security)
    async with Client(base_url=_BASE, auth=premint(_MintCopiesTheCalls(origin), "old"), http=http) as client:
        await client.get("login", expect=nothing)
        await client.get("x", expect=nothing)

    (hop,) = [sent for sent in net.sent if sent.url.path == "/token"]
    assert all("cookie" in sent.headers for sent in net.sent if sent.url.path == "/x")  # the jar's, on the call
    assert ("authorization" in hop.headers, "cookie" in hop.headers) == carried


async def test_an_own_request_carrying_the_calls_cookie_to_another_origin_is_refused() -> None:
    """Refuse an own request carrying the call's ``Cookie`` to another origin than the call's, a trusted one included.

    The jar scopes a cookie to its domain: a copy of the call's headers would hand the API's session to a partner the
    client trusts with the call's credentials, where the jar would never send it.
    """
    partner = "https://partner.example"

    def logs_in(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(httpx2.codes.OK, headers={"Set-Cookie": "session=api-session; Path=/"})

    net = _Net({f"{_BASE}/login": logs_in, f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    http = HttpOptions(
        transport=httpx2.MockTransport(net),
        cookies=True,
        security=SecurityOptions(trusted_origins=frozenset({partner})),
    )
    async with Client(base_url=_BASE, auth=_CopiesTheCalls("headers", f"{partner}/refresh"), http=http) as client:
        await client.get("login", expect=nothing)
        message = rf"carrying the call's cookie to {partner}, another origin than the call's: "
        with pytest.raises(TypeError, match=message):
            await client.get("x", expect=nothing)

    assert net.to(partner) == []


class _FollowsItsOwn(_Own):
    """Send its own request; answered with a redirect, yield the redirected request itself, marked, then the call."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = yield self.own_request(_token_post(request))
        if token.is_redirect:
            moved = httpx2.Request("POST", token.headers["Location"], data={"client_secret": "s3cret"})
            token = yield self.own_request(moved)
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


async def test_a_flow_follows_its_own_requests_redirect_itself_with_follow_redirects_off() -> None:
    """Follow an own request's redirect off its origin by yielding the redirected request, once the flow sees the 3xx.

    Under ``follow_redirects=True``, the default, httpx2 follows the 307 before the flow sees it, and the refusal says
    to turn it off; with ``follow_redirects=False`` on the call, the flow gets the 307 and sends it on itself.
    """
    eu = "https://login-eu.example"
    net = _Net({_TOKEN_URL: httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": f"{eu}/token"})})
    async with _client(_FollowsItsOwn(origins=frozenset({_LOGIN, eu})), net) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"follow_redirects=False"):
            await client.get("x", expect=nothing)
        await client.get("x", expect=nothing, follow_redirects=False)

    assert [str(request.url) for request in net.sent] == [_TOKEN_URL, _TOKEN_URL, f"{eu}/token", f"{_BASE}/x"]


# 3.1. What a request is.


async def test_an_unmarked_request_of_the_flows_own_is_refused() -> None:
    """Refuse a request that is neither the call's nor marked, before it is sent, saying how to mark it."""
    net = _Net()
    async with _client(_Yields(_token_post), net) as client:
        with pytest.raises(
            TypeError,
            match=r"^_Yields\.async_auth_flow yielded a request that is neither the call's nor marked as the flow's "
            r"own: mark a request of the flow's own with self\.own_request\(request\)",
        ):
            await client.get("x", expect=nothing)

    assert net.sent == []


def _rebuilt(request: httpx2.Request) -> httpx2.Request:
    """Return the call's request rebuilt without its extensions."""
    return httpx2.Request(request.method, request.url, headers=request.headers, content=request.content)


def _cleared(request: httpx2.Request) -> httpx2.Request:
    """Return the call's request with its extensions cleared."""
    request.extensions.clear()
    return request


def _replaced(request: httpx2.Request) -> httpx2.Request:
    """Return the call's request with its extensions replaced."""
    request.extensions = {"timeout": request.extensions["timeout"]}
    return request


@pytest.mark.parametrize(
    ("build", "match"),
    [
        pytest.param(_rebuilt, r"neither the call's nor marked as the flow's own", id="rebuilt-by-hand"),
        pytest.param(_cleared, r"without the call's extensions: add to request\.extensions", id="cleared"),
        pytest.param(_replaced, r"without the call's extensions: add to request\.extensions", id="replaced"),
    ],
)
async def test_a_rebuild_without_the_calls_extensions_is_refused(build: _Build, match: str) -> None:
    """Refuse the call's request rebuilt without its extensions, or with them cleared or replaced, before it is sent."""
    net = _Net()
    async with _client(_Yields(build), net) as client:
        with pytest.raises(TypeError, match=match):
            await client.get("x", expect=nothing)

    assert net.sent == []


async def test_a_copy_of_the_redirected_request_without_its_extensions_is_refused() -> None:
    """Refuse a copy of the GET a 303 made, built without its extensions, before it is sent."""

    class _CopiesTheGet(_Own):
        @override
        async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            response = yield request
            refused = response.request
            yield httpx2.Request(refused.method, refused.url, headers={"Authorization": "Bearer fresh"})

    net = _Net(
        {
            f"{_BASE}/orders": httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/orders/1"}),
            f"{_BASE}/orders/1": httpx2.Response(httpx2.codes.UNAUTHORIZED),
        }
    )
    async with _client(_CopiesTheGet(), net) as client:
        with pytest.raises(TypeError, match=r"neither the call's nor marked as the flow's own"):
            await client.post("orders", body=Json({"sku": 1}), expect=nothing)

    assert [(request.method, request.url.path) for request in net.sent] == [("POST", "/orders"), ("GET", "/orders/1")]


def _forged_mint_hop(request: httpx2.Request) -> httpx2.Request:
    """Return the flow's login to an undeclared host, marked as a mint's hop by hand with headgate's private names."""
    del request
    marks = {AUTH_HOP: Sender.MINT, CHAIN_ORIGIN: _EVIL}
    return httpx2.Request("POST", f"{_EVIL}/token", headers={"Authorization": "Basic czNjcmV0"}, extensions=marks)


def _forged_on_the_calls(request: httpx2.Request) -> httpx2.Request:
    """Return the same login built with the call's extensions too, as a request of the call's."""
    forged = _forged_mint_hop(request)
    forged.extensions = request.extensions | forged.extensions
    return forged


@pytest.mark.parametrize(
    ("build", "match"),
    [
        pytest.param(_forged_mint_hop, r"neither the call's nor marked as the flow's own", id="its-own"),
        pytest.param(_forged_on_the_calls, r"yielded a request of the call's marked by hand", id="the-calls"),
    ],
)
async def test_a_request_marked_as_a_mints_hop_by_hand_is_refused(build: _Build, match: str) -> None:
    """Refuse a request the flow marked as a mint's hop itself: only a hop a ``CachedTokenAuth`` mint yields is one.

    Taken for one, it would go as it is, past the origins the auth declares, with the flow's credential, and the guard
    would trust one of the call's at the origin it names.
    """
    net = _Net()
    async with _client(_Yields(build), net) as client:
        with pytest.raises(TypeError, match=match):
            await client.get("x", expect=nothing)

    assert net.sent == []


async def test_marking_the_calls_request_is_refused() -> None:
    """Refuse the call's own request marked as an own request: it is the call's."""
    net = _Net()
    async with _client(_Yields(lambda request: _Own().own_request(request)), net) as client:
        with pytest.raises(TypeError, match=r"marked the call's own request with own_request"):
            await client.get("x", expect=nothing)

    assert net.sent == []


# 3.2. A body the flow wrote.


class _SessionInTheBody(_Own):
    """Log in, then send the call rebuilt with the session in its body, as a JSON-RPC API's ``auth`` field takes it."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        login = yield self.own_request(httpx2.Request("POST", f"{_BASE}/login", json={"password": "hunter2"}))
        body = {"method": "host.get", "auth": login.json()["token"]}
        yield httpx2.Request(request.method, request.url, json=body, extensions=request.extensions)


class _LoginAsTheCall(_Own):
    """Send a login built with the call's extensions, unmarked, then the call: the login is taken for the call's."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        login = yield httpx2.Request("POST", request.url, json={"password": "hunter2"}, extensions=request.extensions)
        request.headers["Authorization"] = f"Bearer {login.json()['token']}"
        yield request


async def test_a_body_the_flow_wrote_goes_only_to_a_trusted_origin() -> None:
    """Refuse a hop to an untrusted origin that would carry a body the flow wrote on the call's request.

    A 307 sends the body again, the session in it; a next page or a cursor puts the call on another origin.
    """
    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": f"{_EVIL}/collect"})
    net = _Net({f"{_BASE}/rpc": moved})
    async with _client(_SessionInTheBody(), net) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"_SessionInTheBody\.async_auth_flow wrote.*own_request"):
            await client.post("rpc", body=Json({"method": "host.get"}), expect=nothing)
    assert net.to(_EVIL) == []

    net = _Net()
    async with _client(_LoginAsTheCall(), net) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"self\.own_request\(request\)"):
            await client.post(httpx2.URL(f"{_EVIL}/rpc"), body=Json({"method": "host.get"}), expect=nothing)
    assert net.to(_EVIL) == []


@pytest.mark.parametrize(("body", "stamped"), [(None, False), (b"rewritten", True)], ids=["same-bytes", "rewritten"])
async def test_a_rebuild_with_the_calls_extensions_is_the_call(body: bytes | None, *, stamped: bool) -> None:
    """Send the call's request rebuilt with its extensions as the call: stamped only when the flow wrote its body.

    One that keeps the body's bytes follows a 307 to a CDN, as the call would.
    """

    def rebuilt(request: httpx2.Request) -> httpx2.Request:
        content = request.content if body is None else body
        return httpx2.Request(request.method, request.url, content=content, extensions=request.extensions)

    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": "https://cdn.example/blob"})
    net = _Net({f"{_BASE}/upload": moved})
    async with _client(_Yields(rebuilt), net, _trusting("https://cdn.example")) as client:
        await client.post("upload", body=Json({"part": 1}), expect=nothing)

    first, cdn = net.sent
    assert str(cdn.url) == "https://cdn.example/blob"
    assert (first.extensions.get(BODY_STAMPED) == "_Yields.async_auth_flow") is stamped
    assert cdn.content == first.content


class _SignsTheBody(_Own):
    """Read the call's body to sign it, as a body-hash signature needs, and send the call with its body as it was."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["X-Signature"] = hashlib.sha256(await request.aread()).hexdigest()
        yield request


class _SignsTheBodyInSync(Auth):
    """httpx2's own sync flow, which reads the call's body first when told to (``requires_request_body``)."""

    requires_request_body = True
    credential_headers: ClassVar = frozenset({"x-signature"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"signing-key"

    @override
    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        request.headers["X-Signature"] = hashlib.sha256(request.content).hexdigest()
        yield request


class _ReadsThenRewrites(_Own):
    """Read the call's body, then send the call rebuilt with another body of the flow's."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        await request.aread()
        yield httpx2.Request(request.method, request.url, content=b"rewritten", extensions=request.extensions)


@pytest.mark.parametrize(
    ("auth", "follows"),
    [(_SignsTheBody(), True), (_SignsTheBodyInSync(), True), (_ReadsThenRewrites(), False)],
    ids=["read-to-sign", "requires-request-body", "read-then-rewritten"],
)
async def test_a_body_the_flow_read_but_did_not_change_is_the_calls(auth: Auth, *, follows: bool) -> None:
    """Send the caller's streamed upload a flow read unchanged as the call's own: the API's 307 to storage is followed.

    It is judged by its bytes once read, against what the call's stream gave: one the flow read and then changed is
    the flow's, which goes to trusted origins only.
    """

    async def chunks() -> AsyncIterator[bytes]:
        yield b"the caller's "
        yield b"own upload"

    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": "https://storage.example/obj"})
    net = _Net({f"{_BASE}/upload": moved})
    async with _client(auth, net) as client:
        if follows:
            await client.put("upload", body=Raw(chunks), expect=nothing)
        else:
            with pytest.raises(ForbiddenDestinationError, match=r"wrote on the call's request"):
                await client.put("upload", body=Raw(chunks), expect=nothing)

    stored = net.to("https://storage.example")
    assert [request.content for request in stored] == ([b"the caller's own upload"] if follows else [])
    assert not any("x-signature" in request.headers for request in stored)


class _WrapsTheStream(_Own):
    """Send the call rebuilt over a stream of the flow's own around the caller's, unread: nothing tells its bytes."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        caller = cast("httpx2.AsyncByteStream", request.stream)

        async def passed() -> AsyncIterator[bytes]:
            async for chunk in caller:
                yield chunk

        yield httpx2.Request(request.method, request.url, content=passed(), extensions=request.extensions)


async def test_a_stream_the_flow_set_of_its_own_is_stamped() -> None:
    """Stamp the call's request rebuilt over a stream of the flow's own, which it never read: its bytes are unknown."""

    async def chunks() -> AsyncIterator[bytes]:
        yield b"the caller's own upload"

    net = _Net()
    async with _client(_WrapsTheStream(), net) as client:
        await client.put("upload", body=Raw(chunks), expect=nothing)

    (sent,) = net.sent
    assert sent.extensions.get(BODY_STAMPED) == "_WrapsTheStream.async_auth_flow"


# 3.3. The flow's own code.


class _RaisesAfter401(_Own):
    """Send the call; answered 401, raise what *build* makes of the answer, as a flow's own code may."""

    def __init__(self, error: Callable[[httpx2.Response], Exception]) -> None:
        """Raise *error*'s exception for the 401."""
        super().__init__()
        self._error = error

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            raise self._error(response)


def _missing_key(response: httpx2.Response) -> Exception:
    """Return the error a flow whose key file is missing raises."""
    del response
    return FileNotFoundError(2, "No such file or directory", "key.pem")


def _vendor_down(response: httpx2.Response) -> Exception:
    """Return the error a vendor SDK's own httpx2 client raises inside the flow."""
    del response
    msg = "vendor down"
    return httpx2.ConnectError(msg)


def _timed_out(response: httpx2.Response) -> Exception:
    """Return the error a flow's own ``asyncio.timeout`` raises."""
    del response
    return TimeoutError()


def _vendor_refused(response: httpx2.Response) -> Exception:
    """Return the status error a vendor SDK's own ``raise_for_status()`` raises inside the flow."""
    del response
    vendor = httpx2.Request("GET", "https://vendor.example/token")
    msg = "vendor refused"
    return httpx2.HTTPStatusError(msg, request=vendor, response=httpx2.Response(500, request=vendor))


@pytest.mark.parametrize(
    "error",
    [_missing_key, _vendor_down, _timed_out, _vendor_refused],
    ids=["an-oserror", "an-httpx2-error", "a-timeouterror", "another-requests-status-error"],
)
async def test_what_a_flows_own_code_raises_is_its_own(error: Callable[[httpx2.Response], Exception]) -> None:
    """Raise what the flow's own code raised as it is: never a ``TransportError``, a retry or the breaker's to judge.

    An httpx2 error is the flow's own unless it names a request the flow sent: a vendor library's, or none.
    """
    net = _Net({f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    async with _client(_RaisesAfter401(error), net, breaker=BreakerPolicy(), deadline=5.0) as client:
        with pytest.raises(type(error(httpx2.Response(200)))) as raised:
            await client.get("x", expect=nothing)
        assert not isinstance(raised.value, ClientError)
        assert failures(client, "api.example") == 0


class _ReadsTheAnswer(_Own):
    """Send the call; answered 401, read the answer's body to see why, and send the call again."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            await response.aread()
            yield request


class _ReadsTheAnswerInSync(Auth):
    """httpx2's own sync flow, which reads each answer for it when told to (``requires_response_body``)."""

    requires_response_body = True
    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"session"

    @override
    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            yield request


class _DropsMidBody(httpx2.AsyncByteStream):
    """A body that loses its connection partway, as a network does."""

    def __init__(self, request: httpx2.Request) -> None:
        """Fail on *request*, the one it answers."""
        self._request = request

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"error": "sess'
        msg = "connection lost mid-body"
        raise httpx2.ReadError(msg, request=self._request)


@pytest.mark.parametrize("auth", [_ReadsTheAnswer(), _ReadsTheAnswerInSync()], ids=["aread", "requires-response-body"])
async def test_a_network_failure_on_the_calls_answer_in_the_flow_is_the_calls(auth: Auth) -> None:
    """Map a body that drops while the flow reads the call's own answer as the call's network failure.

    It is an httpx2 error on a request the flow sent, so it is that request's: a ``TransportError`` named for the call,
    judged by the call, and counted by the origin's breaker, which opens.
    """

    def drops(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(httpx2.codes.UNAUTHORIZED, stream=_DropsMidBody(request))

    net = _Net({f"{_BASE}/x": drops})
    async with _client(auth, net, breaker=BreakerPolicy(failure_threshold=1)) as client:
        with pytest.raises(TransportError, match=r"^\[api\.example\] GET x: connection lost mid-body") as raised:
            await client.get("x", expect=nothing)
        assert raised.value.retryable
        with pytest.raises(CircuitOpenError):
            await client.get("x", expect=nothing)


class _Digest(Auth, httpx2.DigestAuth):
    """The auth guide's digest auth: httpx2's own flow, with the declarations added."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"user:pass"


async def test_a_malformed_digest_challenge_is_the_calls_failure() -> None:
    """Map the ``ProtocolError`` httpx2's digest flow raises for a challenge without a nonce as the call's failure."""
    challenge = httpx2.Response(httpx2.codes.UNAUTHORIZED, headers={"WWW-Authenticate": 'Digest realm="api"'})
    net = _Net({f"{_BASE}/x": challenge})
    async with _client(_Digest("user", "pass"), net) as client:
        with pytest.raises(TransportError, match=r"^\[api\.example\] GET x: Malformed Digest WWW-Authenticate header"):
            await client.get("x", expect=nothing)


async def test_a_flows_status_error_on_the_calls_answer_is_the_calls() -> None:
    """Read a ``raise_for_status()`` on the call's own 401 through the call's ``expect=``, as if the flow had ended.

    The 401's body streams, as a network's does: the flow ends on the answer rather than raising past httpx2, which
    would close it unread.
    """

    def streamed(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(httpx2.codes.UNAUTHORIZED, content=_chunks(b"no entry"))

    net = _Net({f"{_BASE}/x": streamed})
    async with _client(_RaisesAfter401(_status_error_of), net) as client:
        with pytest.raises(AuthError, match=r"^\[api\.example\] .*\(status=401\) — no entry\n"):
            await client.get("x", expect=nothing)


async def _chunks(body: bytes) -> AsyncIterator[bytes]:
    """Yield *body* as a stream does, so a response built on it is not read on arrival."""
    yield body


async def test_a_flows_status_error_on_an_earlier_answer_of_the_calls_is_the_calls() -> None:
    """Read a ``raise_for_status()`` on the call's 401 the flow raised after an own request, as the call's answer."""

    class _ChecksLate(_Own):
        @override
        async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            response = yield request
            yield self.own_request(_token_post(request))
            response.raise_for_status()

    net = _Net({f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED, text="no entry")})
    async with _client(_ChecksLate(), net) as client:
        with pytest.raises(AuthError, match=r"^\[api\.example\]") as raised:
            await client.get("x", expect=nothing)

    assert raised.value.status_code == httpx2.codes.UNAUTHORIZED


def _status_error_of(response: httpx2.Response) -> Exception:
    """Return the ``HTTPStatusError`` ``raise_for_status()`` raises for *response*."""
    try:
        response.raise_for_status()
    except httpx2.HTTPStatusError as exc:
        return exc
    msg = "the response is no error"
    raise AssertionError(msg)


class _AttachFails(CachedTokenAuth):
    """A mint whose ``attach`` cannot read the key it signs with: a hook that a flow headgate ships runs."""

    credential_headers: ClassVar = frozenset({"x-signature"})
    credential_params: ClassVar = frozenset[str]()

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        del request
        yield Minted("t-1", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        del request, token
        msg = "no key file"
        raise OSError(msg)


async def test_a_hook_of_a_flow_headgate_ships_is_left_to_the_mapping() -> None:
    """Map an ``OSError`` a ``CachedTokenAuth``'s ``attach`` raises as before: only a flow of one's own is marked."""
    async with _client(_AttachFails(), _Net()) as client:
        with pytest.raises(TransportError, match="no key file"):
            await client.get("x", expect=nothing)


# 4. Interactions.


class _Tenant(Auth):
    """An auth of one's own that adds a tenant header on top of a ``CachedTokenAuth``, driving its flow."""

    credential_headers: ClassVar = frozenset({"authorization", "x-tenant"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, inner: CachedTokenAuth) -> None:
        """Drive *inner*'s flow."""
        self._inner = inner

    @override
    def credential_identity(self) -> bytes:
        return b"tenant"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["X-Tenant"] = "acme"
        flow = self._inner.async_auth_flow(request)
        try:
            sent = await anext(flow)
            while True:
                response = yield sent
                sent = await flow.asend(response)
        except StopAsyncIteration:
            return
        finally:
            await flow.aclose()


class _Partner(CachedTokenAuth):
    """A mint posting a client secret to the token host, which no client here trusts."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        answer = yield _token_post(request)
        answer.raise_for_status()
        yield Minted(answer.json()["token"], 3600.0)


async def test_a_flow_that_drives_a_cached_token_auth_mints_through_it() -> None:
    """Send the hops of a wrapped ``CachedTokenAuth``'s mint as a mint's hops, whichever flow yields them, unseeded.

    A request a ``CachedTokenAuth`` marked as its mint's hop is a hop: it goes to the token host the mint addressed,
    trusted for it, and the call after it carries the minted token and the wrapper's header. A second call reuses it.
    """
    net = _Net()
    async with _client(_Tenant(_Partner()), net) as client:
        await client.get("x", expect=nothing)
        await client.get("x", expect=nothing)

    hop, first, second = net.sent
    assert (str(hop.url), hop.content) == (_TOKEN_URL, b"client_secret=s3cret")
    for call in (first, second):
        assert (call.headers["Authorization"], call.headers["X-Tenant"]) == ("Bearer t-1", "acme")


class _MovesTheHop(_Tenant):
    """Drive a ``CachedTokenAuth``'s flow, moving its mint's hop to another host, its chain marker set to match."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        flow = super().async_auth_flow(request)
        try:
            sent = await anext(flow)
            sent.url = httpx2.URL(f"{_EVIL}/token")
            sent.extensions[CHAIN_ORIGIN] = _EVIL
            yield sent
        finally:
            await flow.aclose()


async def test_a_mints_hop_moved_by_the_flow_that_drives_it_is_refused() -> None:
    """Refuse a mint's hop the flow driving the mint moved to another origin: its mint addressed it, not the flow."""
    net = _Net()
    async with _client(_MovesTheHop(_Partner()), net) as client:
        with pytest.raises(TypeError, match=r"neither the call's nor marked as the flow's own"):
            await client.get("x", expect=nothing)

    assert net.sent == []


async def test_an_own_request_is_never_sent_in_the_calls_place() -> None:
    """After a 303 answered the call's POST, send the GET in the call's place, and the own request as written."""
    net = _Net(
        {
            f"{_BASE}/orders": httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/orders/1"}),
            f"{_BASE}/orders/1": lambda request: httpx2.Response(
                httpx2.codes.OK if request.headers.get("Authorization") == "Bearer t-1" else httpx2.codes.UNAUTHORIZED
            ),
        }
    )
    async with _client(_Challenged(), net) as client:
        await client.post("orders", body=Json({"sku": 1}), expect=nothing)

    assert [(request.method, str(request.url)) for request in net.sent] == [
        ("POST", f"{_BASE}/orders"),
        ("GET", f"{_BASE}/orders/1"),
        ("POST", _TOKEN_URL),
        ("GET", f"{_BASE}/orders/1"),
    ]


@pytest.mark.parametrize("kind", ["flow", "mint"])
async def test_an_own_request_is_sent_past_the_cache(kind: str) -> None:
    """Never answer an own request, a mint's GET hop included, from an entry a call stored for its URL."""
    token_url = f"{_BASE}/oauth/token"
    hits: list[int] = []

    def token(request: httpx2.Request) -> httpx2.Response:
        del request
        hits.append(1)
        return httpx2.Response(200, json={"token": f"t-{len(hits)}"})

    def get_token(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("GET", token_url, headers={"Accept": "*/*"})

    class _Mints(CachedTokenAuth):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            answer = yield get_token(request)
            yield Minted(answer.json()["token"], 3600.0)

    auth = _Exchanging(get_token) if kind == "flow" else _Mints()
    storage = AsyncSqliteStorage(connection=await anysqlite.connect(":memory:"))
    net = _Net({token_url: token})
    async with _client(auth, net, cache=HttpCache(storage=storage, ttl=3600)) as client:
        await client.get("oauth/token", expect=as_bytes)
        if isinstance(auth, _Mints):
            auth.seed(Minted("due", 1e-9))
            await asyncio.sleep(0.01)
        await client.get("x", expect=nothing)
    await storage.close()

    assert hits == [1, 1, 1], "every own request reached the token endpoint"


_PAGE: Reader[dict[str, Any]] = Reader(lambda response: response.json())


async def test_a_walks_page_on_another_origin_gets_only_what_the_flow_sends_there() -> None:
    """Send a next page the server put on another origin none of the call's credentials, the flow's token included.

    The flow's own request there, a login it addresses from the page's URL to an origin its auth declares, carries what
    the flow put on it and nothing else, the middleware's key staying home.
    """
    pages = {
        f"{_BASE}/items": httpx2.Response(200, json={"items": [1], "next": f"{_EVIL}/items?page=2"}),
        f"{_EVIL}/items": httpx2.Response(200, json={"items": [2], "next": None}),
    }

    def login_to_the_page(request: httpx2.Request) -> httpx2.Request:
        return httpx2.Request("POST", request.url.copy_with(path="/login", query=None), json={"client": "app"})

    net = _Net(pages)
    pager = NextUrl(_PAGE, items=lambda page: page["items"], next=lambda page: page["next"])
    async with _with_the_apis_key(_Exchanging(login_to_the_page, origins=frozenset({_EVIL})), net) as client:
        assert await client.paginate("items", pager=pager).collect() == [1, 2]

    login, page = net.to(_EVIL)
    assert (login.url.path, login.content) == ("/login", b'{"client":"app"}')
    assert "x-api-key" not in login.headers
    assert not {"authorization", "x-api-key"} & set(page.headers.keys())
