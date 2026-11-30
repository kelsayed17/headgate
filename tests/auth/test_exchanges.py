# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""An auth flow's own requests: an exchange it marks with ``Auth.exchange``, and everything else it yields.

A request a flow yields is the call's when it carries the call's context, an exchange when the flow marked it, and
refused otherwise. An exchange gets what a ``CachedTokenAuth`` mint's hop gets: it goes only to an origin the client
trusts and is held there, takes the call's timeouts and ``User-Agent``, fails as its own, sends as its own, and is
never answered from the cache. A body the flow writes on a request of the call's goes only to a trusted origin, and
what the flow's own code raises is its own.
"""

from __future__ import annotations

import asyncio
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
from headgate.errors import CircuitOpenError, ClientConfigurationError, ForbiddenDestinationError, ResponseTooLargeError
from headgate.pagination import NextUrl
from headgate.security._credentials import BODY_STAMPED
from tests.support.breakers import failures

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping

    from headgate import Next
    from headgate.events import CallView, Event

_BASE = "https://api.example"
#: The token host the flows here exchange with, which the clients here trust unless a test says otherwise.
_LOGIN = "https://login.example"
_TOKEN_URL = f"{_LOGIN}/token"
_EVIL = "https://evil.example"
_RATE = Rate.per_second(1000)
#: The call's deadline where a test reads what it cuts.
_DEADLINE = 5.0

#: What a route answers: a response, or a function of the request that returns one or raises.
type _Reply = httpx2.Response | Callable[[httpx2.Request], httpx2.Response]

#: A flow's builder of its exchange, from the call's request.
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
    """Return a client with *auth* over *net*, trusting the token host unless *http* says otherwise."""
    options = _trusting(_LOGIN) if http is None else http
    return Client(
        base_url=_BASE,
        auth=auth,
        policy=CallPolicy(rate=_RATE, retry=retry, breaker=breaker, cache=cache, deadline=deadline),
        http=HttpOptions(transport=httpx2.MockTransport(net), security=options.security, user_agent=options.user_agent),
    )


def _token_post(request: httpx2.Request) -> httpx2.Request:
    """Return the token request the flows here send of their own: a client secret posted to the token host."""
    del request
    return httpx2.Request("POST", _TOKEN_URL, data={"client_secret": "s3cret"})


class _Own(Auth):
    """An auth of one's own that sets ``Authorization``; each subclass writes its flow."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, build: _Build = _token_post) -> None:
        """Build the flow's exchange with *build*, from the call's request."""
        self.build = build

    @override
    def credential_identity(self) -> bytes:
        return b"client-secret"


class _Exchanging(_Own):
    """Exchange a client secret for a token before the call, then send the call bearing the token."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = yield self.exchange(self.build(request))
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _Raising(_Own):
    """Exchange first, then raise the exchange's own status error, as a flow that checks its answer does."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = yield self.exchange(self.build(request))
        token.raise_for_status()
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _Challenged(_Own):
    """Send the call; answered 401, exchange as a registry's realm flow does, and send the call again."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code != httpx2.codes.UNAUTHORIZED:
            return
        token = yield self.exchange(self.build(request))
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _GivesUp(_Own):
    """Send the call; answered 401, exchange, and give up when the exchange fails."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code != httpx2.codes.UNAUTHORIZED:
            return
        token = yield self.exchange(self.build(request))
        if token.status_code != httpx2.codes.OK:
            return
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


class _RevokesAfter(_Own):
    """Send the call, then an exchange of its own that revokes the token, and end there."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        yield request
        yield self.exchange(httpx2.Request("POST", f"{_LOGIN}/revoke"))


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


async def test_exchange_marks_and_returns_the_request() -> None:
    """Return the request it marks, which a flow then sends as its own: prepared, with the call's ``User-Agent``."""
    hop = httpx2.Request("POST", _TOKEN_URL)
    assert _Exchanging().exchange(hop) is hop

    net = _Net()
    async with _client(_Exchanging(), net) as client:
        assert await client.get("x", expect=as_json) == {"token": "t-1", "ok": True}

    exchange, call = net.sent
    assert str(exchange.url) == _TOKEN_URL
    assert exchange.headers["User-Agent"] == call.headers["User-Agent"]
    assert call.headers["Authorization"] == "Bearer t-1"


@pytest.mark.parametrize(
    ("hop", "error", "match"),
    [
        pytest.param(
            _TOKEN_URL, TypeError, r"^_Exchanging\.async_auth_flow passed exchange\(\) .*\(got str\)$", id="a-str"
        ),
        pytest.param(httpx2.Request("POST", "/token"), ValueError, r"relative URL, /token", id="a-relative-url"),
    ],
)
def test_exchange_refuses_what_is_no_absolute_request(hop: object, error: type[Exception], match: str) -> None:
    """Refuse anything but a request, named by its type alone, and a relative URL, which is never joined on."""
    with pytest.raises(error, match=match):
        _Exchanging().exchange(cast("Any", hop))


def test_exchange_names_its_own_host() -> None:
    """Send a copied ``Host`` as the exchange's own, and refuse framing headers copied from another body."""
    hop = _Exchanging().exchange(httpx2.Request("POST", _TOKEN_URL, headers={"Host": "api.example"}, content=b"ab"))
    assert hop.headers["Host"] == "login.example"

    for framing in ({"Content-Length": "99"}, {"Transfer-Encoding": "chunked"}):
        copied = httpx2.Request("POST", _TOKEN_URL, headers=framing, content=b"ab")
        with pytest.raises(TypeError, match=r"frames another body"):
            _Exchanging().exchange(copied)


def test_exchange_leaves_a_streamed_bodys_framing_to_the_send() -> None:
    """Mark an exchange whose body streams as it is: the send holds a stream to the length it states."""

    async def chunks() -> AsyncIterator[bytes]:
        yield b"ab"

    streamed = httpx2.Request("POST", _TOKEN_URL, headers={"Content-Length": "2"}, content=chunks())
    assert _Exchanging().exchange(streamed).headers["Content-Length"] == "2"


async def test_exchange_is_refused_while_a_mint_runs() -> None:
    """Refuse the marker inside a ``CachedTokenAuth``'s mint, whose every request is an exchange already."""

    class _MarksItsHop(CachedTokenAuth):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            answer = yield self.exchange(httpx2.Request("POST", _TOKEN_URL))
            yield Minted(answer.json()["token"], 3600.0)

    net = _Net()
    async with _client(_MarksItsHop(), net) as client:
        with pytest.raises(TypeError, match=r"^_MarksItsHop\.mint called exchange\(\): every request a mint yields"):
            await client.get("x", expect=nothing)
    assert net.sent == []


async def test_an_override_of_exchange_that_does_not_mark_is_refused() -> None:
    """Refuse at the yield what an override of the marker hands back unmarked, as any request of the flow's own."""

    class _Forgets(_Exchanging):
        @override
        def exchange(self, request: httpx2.Request, /) -> httpx2.Request:
            return request

    net = _Net()
    async with _client(_Forgets(), net) as client:
        with pytest.raises(TypeError, match=r"neither the call's nor an exchange"):
            await client.get("x", expect=nothing)
    assert net.sent == []


# 2.1 and 2.2. Where an exchange may go.


@pytest.mark.parametrize(
    ("target", "followed"),
    [
        pytest.param(f"{_EVIL}/token", False, id="untrusted"),
        pytest.param("https://login.example:8443/token", False, id="another-port"),
        pytest.param("https://login-eu.example/token", True, id="another-trusted-origin"),
        pytest.param(f"{_LOGIN}/v2/token", True, id="its-own-origin"),
    ],
)
async def test_an_exchange_is_held_to_the_trusted_origins(target: str, *, followed: bool) -> None:
    """Follow an exchange's redirect within the trusted origins, and refuse one off them before it is sent."""
    redirect = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": target})
    net = _Net({_TOKEN_URL: redirect})
    async with _client(_Exchanging(), net, _trusting(_LOGIN, "https://login-eu.example")) as client:
        if followed:
            await client.get("x", expect=nothing)
        else:
            with pytest.raises(ForbiddenDestinationError, match=r"_Exchanging's exchange"):
                await client.get("x", expect=nothing)

    hops = [str(request.url) for request in net.sent]
    assert hops[:2] == [_TOKEN_URL, target] if followed else hops == [_TOKEN_URL]


async def test_a_mint_hops_redirect_to_a_trusted_origin_is_followed() -> None:
    """Follow a mint's hop redirected to ``base_url``'s origin, which the client trusts, where it was refused."""

    class _Mints(CachedTokenAuth):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            answer = yield httpx2.Request("POST", "https://auth.example/token", data={"client_secret": "s3cret"})
            yield Minted(answer.json()["token"], 3600.0)

    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": f"{_BASE}/oauth/token"})
    net = _Net({"https://auth.example/token": moved})
    async with _client(_Mints(), net, HttpOptions()) as client:
        await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == [
        "https://auth.example/token",
        f"{_BASE}/oauth/token",
        f"{_BASE}/x",
    ]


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


@pytest.mark.parametrize(
    "build",
    [_with_body, _with_basic, _with_the_calls_headers, _bare],
    ids=["a-body", "a-header-credential", "the-calls-headers", "nothing"],
)
async def test_an_exchange_goes_only_to_a_trusted_origin(build: _Build) -> None:
    """Refuse an exchange addressed to an origin the client does not trust, whatever it carries, before it is sent.

    A server may have named the origin (a 401's ``Bearer realm``): what the flow sends there is its credential.
    """
    net = _Net({f"{_BASE}/v2": httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    async with _client(_Challenged(build), net, HttpOptions()) as client:
        view = client.with_options(headers={"X-View-Key": "view-secret"})
        with pytest.raises(ClientConfigurationError, match=r"https://evil\.example, .*trusted_origins") as raised:
            await view.get("v2", expect=nothing, headers={"X-Call-Key": "call-secret"})

    assert net.to(_EVIL) == []
    assert raised.value.source == "_Challenged"


@pytest.mark.parametrize("origin", [_LOGIN, _BASE], ids=["a-trusted-origin", "base-urls-origin"])
async def test_an_exchange_to_a_trusted_origin_goes_as_written(origin: str) -> None:
    """Send an exchange to a trusted origin, or ``base_url``'s, with its headers and body as the flow wrote them."""

    def basic(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", f"{origin}/token", headers={"Authorization": "Basic dXNlcjpwYXNz"}, content=b"x")

    net = _Net()
    async with _client(_Exchanging(basic), net) as client:
        await client.get("x", expect=nothing)

    exchange, _ = net.sent
    assert exchange.headers["Authorization"] == "Basic dXNlcjpwYXNz"
    assert exchange.content == b"x"


async def test_an_exchanges_own_names_need_no_declaration() -> None:
    """Send an exchange's own header and query parameter, which the auth does not declare, to a trusted origin."""

    def undeclared(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("GET", f"{_TOKEN_URL}?client_id=app", headers={"X-Client-Secret": "s3cret"})

    net = _Net()
    async with _client(_Exchanging(undeclared), net) as client:
        await client.get("x", expect=nothing)

    exchange, _ = net.sent
    assert exchange.headers["X-Client-Secret"] == "s3cret"
    assert exchange.url.params["client_id"] == "app"


# 2.3 to 2.6. What an exchange gets.


async def test_an_exchange_takes_the_calls_timeouts_and_user_agent() -> None:
    """Send an exchange with the call's timeouts, each cut to its deadline, and the client's ``User-Agent``."""
    net = _Net()
    async with _client(_Exchanging(), net, _trusting(_LOGIN, user_agent="shop/1.0"), deadline=_DEADLINE) as client:
        await client.get("x", expect=nothing)

    exchange, call = net.sent
    timeout = exchange.extensions["timeout"]
    assert set(timeout) == set(call.extensions["timeout"])
    assert all(seconds is not None and seconds <= _DEADLINE for seconds in timeout.values())
    assert exchange.headers["User-Agent"] == call.headers["User-Agent"]
    assert exchange.headers["User-Agent"].startswith("shop/1.0 headgate/")


async def test_an_exchanges_own_timeout_and_user_agent_win() -> None:
    """Keep a ``timeout`` extension and a ``User-Agent`` the exchange sets itself."""
    own = {"connect": 1.0, "read": 2.0, "write": 1.0, "pool": 1.0}

    def chosen(request: httpx2.Request) -> httpx2.Request:
        del request
        return httpx2.Request("POST", _TOKEN_URL, headers={"User-Agent": "own/1"}, extensions={"timeout": own})

    net = _Net()
    async with _client(_Exchanging(chosen), net) as client:
        await client.get("x", expect=nothing)

    exchange, _ = net.sent
    assert exchange.extensions["timeout"] == own
    assert exchange.headers["User-Agent"] == "own/1"


async def test_an_exchanges_answer_arrives_read_and_capped() -> None:
    """Hand the flow its exchange's answer read, so ``.json()`` works, and refuse one past 1 MiB as the exchange's."""
    huge = httpx2.Response(httpx2.codes.OK, content=b"x" * (2 * 1024 * 1024))
    net = _Net({_TOKEN_URL: huge})
    async with _client(_Exchanging(), net) as client:
        with pytest.raises(ResponseTooLargeError, match=r"for https://login\.example/token \(exchange\)") as raised:
            await client.get("x", expect=nothing)

    assert raised.value.source == "_Exchanging"


async def test_an_exchanges_network_failure_is_its_own() -> None:
    """Name a refused connection to the token host for the auth and the exchange, never for the call."""
    net = _Net({_TOKEN_URL: _refused})
    async with _client(_Exchanging(), net) as client:
        with pytest.raises(TransportError) as raised:
            await client.get("x", expect=nothing)

    assert str(raised.value).startswith("[_Exchanging] POST https://login.example/token (exchange): refused")
    assert raised.value.retryable
    assert raised.value.sent is False


@pytest.mark.parametrize(
    ("status", "kind", "retryable", "retry_after"),
    [
        pytest.param(httpx2.codes.UNAUTHORIZED, AuthError, False, None, id="401"),
        pytest.param(httpx2.codes.SERVICE_UNAVAILABLE, UpstreamStatusError, True, 3.0, id="503"),
    ],
)
async def test_an_exchanges_status_error_is_its_own(
    status: int, kind: type[UpstreamStatusError], *, retryable: bool, retry_after: float | None
) -> None:
    """Map a ``raise_for_status()`` on an exchange's answer as a token endpoint's status, never as the call's."""
    answer = httpx2.Response(status, headers={"Retry-After": "3"}, json={"error": "invalid_client"})
    net = _Net({_TOKEN_URL: answer})
    async with _client(_Raising(), net) as client:
        with pytest.raises(kind) as raised:
            await client.get("x", expect=nothing)

    error = raised.value
    assert type(error) is kind
    assert str(error).startswith("[_Raising] exchange failed for POST https://login.example/token")
    assert (error.status_code, error.retryable, error.retry_after) == (status, retryable, retry_after)


@pytest.mark.parametrize("kind", ["flow", "mint", "a-5xx"])
async def test_an_exchange_to_the_calls_origin_is_charged_as_the_calls_send(kind: str) -> None:
    """Charge the API origin's breaker for an exchange to its own origin that fails, as it would charge the call's send.

    A refused connection counts, a mint's hop's too, and so does a 5xx the flow raises as the exchange's error.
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
async def test_an_exchange_to_another_origin_is_charged_to_none(flow: type[_Own]) -> None:
    """Charge no breaker for an exchange to another origin that cannot connect, before the call's send or after it."""
    net = _Net({_TOKEN_URL: _refused, f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    async with _client(flow(), net, breaker=BreakerPolicy()) as client:
        with pytest.raises(TransportError, match=r"\(exchange\)"):
            await client.get("x", expect=nothing)
        assert failures(client, "api.example") == 0
        assert failures(client, "login.example") == 0


async def test_a_deadline_during_an_exchange_charges_no_breaker() -> None:
    """Charge nothing for the call's deadline passing while its exchange, to the API's own origin, waits.

    The call went out first and was answered 401, so the deadline cuts it after it reached the network, which alone
    would charge the origin: the time the exchange waits is the credential host's.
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


async def test_an_exchanges_sends_are_not_the_calls() -> None:
    """Leave the call's ``sent`` and ``retryable`` as they stand when its exchange wrote its form and then dropped."""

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
async def test_an_exchange_is_retried_under_the_clients_policy(*, with_the_calls_extensions: bool) -> None:
    """Re-send an exchange's 503 under the client's retry policy, though the call says ``retry=None``.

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


async def test_a_middleware_sees_an_exchange_as_a_call_of_its_own() -> None:
    """Show a middleware the exchange's own call in ``call_view``, and no observer any event for it."""
    views, events = _Views(), _Events()
    client = Client(
        base_url=_BASE,
        auth=_Exchanging(),
        policy=CallPolicy(rate=_RATE, retry=None),
        http=HttpOptions(transport=httpx2.MockTransport(_Net()), security=_trusting(_LOGIN).security),
        middleware=(views,),
        observers=(events,),
    )
    async with client:
        await client.get("x", expect=nothing)

    (exchange_url, exchange), (call_url, call) = views.seen
    assert (exchange_url, call_url) == (_TOKEN_URL, f"{_BASE}/x")
    assert exchange is not None
    assert call is not None
    assert (exchange.call.method, exchange.call.full_url, exchange.attempt) == ("POST", _TOKEN_URL, 1)
    assert exchange.remaining is None
    assert call.call.full_url == f"{_BASE}/x"
    assert {event.call.full_url for event in events.seen if event.call is not None} == {f"{_BASE}/x"}


async def test_a_flow_that_gives_up_raises_the_exchanges_error() -> None:
    """Raise the exchange's own error for a flow that ends on its failed exchange, not its 503 as the call's."""
    net = _Net(
        {
            f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED),
            _TOKEN_URL: httpx2.Response(httpx2.codes.SERVICE_UNAVAILABLE),
        }
    )
    async with _client(_GivesUp(), net, breaker=BreakerPolicy()) as client:
        with pytest.raises(UpstreamStatusError, match=r"^\[_GivesUp\] exchange failed for POST https://login\.example"):
            await client.get("x", expect=nothing)
        assert failures(client, "api.example") == 0


async def test_a_flow_that_ends_on_an_exchanges_success_is_refused() -> None:
    """Refuse a flow that ends on an exchange it got an answer to: that answer would be taken for the call's."""
    net = _Net()
    async with _client(_RevokesAfter(), net) as client:
        with pytest.raises(TypeError, match=r"^_RevokesAfter\.async_auth_flow ended on an exchange"):
            await client.get("x", expect=nothing)

    assert [str(request.url) for request in net.sent] == [f"{_BASE}/x", f"{_LOGIN}/revoke"]


# 3.1. What a request is.


async def test_an_unmarked_request_of_the_flows_own_is_refused() -> None:
    """Refuse a request that is neither the call's nor marked, before it is sent, saying how to mark it."""
    net = _Net()
    async with _client(_Yields(_token_post), net) as client:
        with pytest.raises(
            TypeError,
            match=r"^_Yields\.async_auth_flow yielded a request that is neither the call's nor an exchange: mark a "
            r"request of the flow's own with self\.exchange\(request\)",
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
        pytest.param(_rebuilt, r"neither the call's nor an exchange", id="rebuilt-by-hand"),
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
        with pytest.raises(TypeError, match=r"neither the call's nor an exchange"):
            await client.post("orders", body=Json({"sku": 1}), expect=nothing)

    assert [(request.method, request.url.path) for request in net.sent] == [("POST", "/orders"), ("GET", "/orders/1")]


async def test_marking_the_calls_request_is_refused() -> None:
    """Refuse the call's own request marked as an exchange: it is the call's."""
    net = _Net()
    async with _client(_Yields(lambda request: _Own().exchange(request)), net) as client:
        with pytest.raises(TypeError, match=r"marked the call's own request as an exchange"):
            await client.get("x", expect=nothing)

    assert net.sent == []


# 3.2. A body the flow wrote.


class _SessionInTheBody(_Own):
    """Log in, then send the call rebuilt with the session in its body, as a JSON-RPC API's ``auth`` field takes it."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        login = yield self.exchange(httpx2.Request("POST", f"{_BASE}/login", json={"password": "hunter2"}))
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
        with pytest.raises(ForbiddenDestinationError, match=r"_SessionInTheBody\.async_auth_flow wrote.*exchange"):
            await client.post("rpc", body=Json({"method": "host.get"}), expect=nothing)
    assert net.to(_EVIL) == []

    net = _Net()
    async with _client(_LoginAsTheCall(), net) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"self\.exchange\(request\)"):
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
    async with _client(_Yields(rebuilt), net, _trusting(_LOGIN, "https://cdn.example")) as client:
        await client.post("upload", body=Json({"part": 1}), expect=nothing)

    first, cdn = net.sent
    assert str(cdn.url) == "https://cdn.example/blob"
    assert (first.extensions.get(BODY_STAMPED) == "_Yields.async_auth_flow") is stamped
    assert cdn.content == first.content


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
    """Raise what the flow's own code raised as it is: never a ``TransportError``, a retry or the breaker's to judge."""
    net = _Net({f"{_BASE}/x": httpx2.Response(httpx2.codes.UNAUTHORIZED)})
    async with _client(_RaisesAfter401(error), net, breaker=BreakerPolicy(), deadline=5.0) as client:
        with pytest.raises(type(error(httpx2.Response(200)))) as raised:
            await client.get("x", expect=nothing)
        assert not isinstance(raised.value, ClientError)
        assert failures(client, "api.example") == 0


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
    """Read a ``raise_for_status()`` on the call's 401 the flow raised after an exchange, as the call's answer."""

    class _ChecksLate(_Own):
        @override
        async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            response = yield request
            yield self.exchange(_token_post(request))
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


async def test_an_exchange_is_never_sent_in_the_calls_place() -> None:
    """After a 303 answered the call's POST, send the GET in the call's place, and the exchange as written."""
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
async def test_an_exchange_is_sent_past_the_cache(kind: str) -> None:
    """Never answer an exchange, a mint's GET hop included, from an entry a call stored for its URL."""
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

    assert hits == [1, 1, 1], "every exchange reached the token endpoint"


_PAGE: Reader[dict[str, Any]] = Reader(lambda response: response.json())


async def test_a_walks_page_on_another_origin_takes_no_exchange_there() -> None:
    """Refuse the login a flow addresses from a next page the server put on another origin: the password stays."""
    pages = {
        f"{_BASE}/items": httpx2.Response(200, json={"items": [1], "next": f"{_EVIL}/items?page=2"}),
        f"{_EVIL}/items": httpx2.Response(200, json={"items": [2], "next": None}),
    }

    def login_to_the_page(request: httpx2.Request) -> httpx2.Request:
        return httpx2.Request("POST", request.url.copy_with(path="/login", query=None), json={"password": "hunter2"})

    net = _Net(pages)
    pager = NextUrl(_PAGE, items=lambda page: page["items"], next=lambda page: page["next"])
    async with _client(_Exchanging(login_to_the_page), net) as client:
        with pytest.raises(ClientConfigurationError, match=r"https://evil\.example"):
            await client.paginate("items", pager=pager).collect()

    assert net.to(_EVIL) == []
