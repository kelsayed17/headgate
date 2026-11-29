# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A ``CachedTokenAuth`` whose mint fails reports the token endpoint's failure, never the API call's.

A mint usually runs on a client of its own. Without the mapping, its ``ConnectError`` became a ``TransportError``
naming the API URL and was charged to the API host's circuit breaker, a ``raise_for_status()`` became a transport
error rather than the status it was, and an unreadable token response escaped the ``ClientError`` tree.
"""

from __future__ import annotations

import gzip
import math
import traceback
from typing import TYPE_CHECKING, ClassVar, cast, override

import httpx2
import pytest

from headgate import (
    Auth,
    AuthError,
    CachedTokenAuth,
    CallPolicy,
    Client,
    ClientTimeoutError,
    HttpOptions,
    Minted,
    RetryPolicy,
    Timeouts,
    TransportError,
    UpstreamStatusError,
)
from headgate._auth import _MAX_MINT_RESPONSE_BYTES
from headgate._responses import as_bytes, nothing
from headgate.errors import ClientConfigurationError, DecodeError, ResponseParseError, ResponseTooLargeError
from headgate.testing import FakeTransport
from tests.support.breakers import failures

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

_API_HOST = "api.example.test"
_EXCHANGE_URL = "https://auth.example.test/token?client_secret=S3CR3T"
#: The token URL as every message names it.
_LOGGED_EXCHANGE_URL = "https://auth.example.test/token?client_secret=***"


class _MintsOver(CachedTokenAuth):
    """Mint on a client of its own over *handler*, reading ``access_token`` from a checked JSON response."""

    def __init__(self, handler: Callable[[httpx2.Request], httpx2.Response]) -> None:
        """Send the token exchange to *handler*."""
        super().__init__()
        self._handler = handler

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(self._handler)) as client:
            response = await client.post(_EXCHANGE_URL)
        response.raise_for_status()
        yield Minted(str(response.json()["access_token"]), 3600.0)


class _Raises(CachedTokenAuth):
    """Mint by raising *exc*, for a failure no real exchange produces on demand."""

    def __init__(self, exc: Exception) -> None:
        """Raise *exc* from every mint."""
        super().__init__()
        self._exc = exc

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        raise self._exc
        yield  # unreachable: the yield makes this the async generator a mint is


class _FlowReadsJson(CachedTokenAuth):
    """Mint through the owning client's stack, reading the token out of the JSON body of a hop to *url*."""

    def __init__(self, url: str = f"https://{_API_HOST}/token") -> None:
        """Send the exchange to *url*."""
        super().__init__()
        self._url = url

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        response = yield httpx2.Request("POST", self._url)
        yield Minted(response.json()["access_token"], 3600.0)


def _api(auth: Auth, handler: Callable[[httpx2.Request], httpx2.Response] | None = None) -> Client:
    """Return a client of the API host signing with *auth*, every API call answering 200 unless *handler* says."""
    return Client(
        base_url=f"https://{_API_HOST}",
        auth=auth,
        policy=CallPolicy(retry=RetryPolicy(attempts=1)),
        http=HttpOptions(transport=httpx2.MockTransport(handler or (lambda _r: httpx2.Response(httpx2.codes.OK)))),
    )


async def _call(auth: Auth, handler: Callable[[httpx2.Request], httpx2.Response] | None = None) -> None:
    """Make one API call signed by *auth*, closing the client afterwards."""
    async with _api(auth, handler) as client:
        await client.get("series", expect=as_bytes)


def _assert_unchained(error: BaseException, original: type[BaseException]) -> None:
    """Assert *error* carries no link to the raw failure, whose message may name the token URL unredacted.

    A note names the original's type instead, so the cause is still on record.
    """
    assert (error.__cause__, error.__context__) == (None, None)
    assert any(note.startswith(f"from {original.__name__}") for note in getattr(error, "__notes__", []))


def _refused(request: httpx2.Request) -> httpx2.Response:
    """Fail the exchange as an unreachable token host does."""
    msg = "connection refused"
    raise httpx2.ConnectError(msg, request=request)


def _slow(request: httpx2.Request) -> httpx2.Response:
    """Fail the exchange as a token host that never answers does."""
    msg = "timed out"
    raise httpx2.ReadTimeout(msg, request=request)


async def test_an_unreachable_token_host_names_the_token_endpoint_and_spares_the_api_host() -> None:
    """Name the token endpoint (its secret redacted), chain the cause, and leave the API host's breaker untouched."""
    client = _api(_MintsOver(_refused))
    with pytest.raises(TransportError) as raised:
        async with client:
            await client.get("series", expect=as_bytes)

    assert type(raised.value) is TransportError
    assert str(raised.value) == f"[_MintsOver] POST {_LOGGED_EXCHANGE_URL} (token mint): connection refused"
    _assert_unchained(raised.value, httpx2.ConnectError)
    assert failures(client, _API_HOST) == 0


async def test_a_token_host_that_times_out_is_a_client_timeout() -> None:
    """Map a timed-out exchange to ``ClientTimeoutError``, as a timed-out API call is."""
    with pytest.raises(ClientTimeoutError):
        await _call(_MintsOver(_slow))


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (httpx2.codes.UNAUTHORIZED, AuthError),
        (httpx2.codes.FORBIDDEN, AuthError),
        (httpx2.codes.BAD_REQUEST, UpstreamStatusError),
        (httpx2.codes.SERVICE_UNAVAILABLE, UpstreamStatusError),
    ],
)
async def test_a_checked_token_response_is_the_status_it_was(status: int, kind: type[UpstreamStatusError]) -> None:
    """Map a mint's ``raise_for_status()`` through the status ladder, naming the endpoint and its reason."""
    auth = _MintsOver(lambda _r: httpx2.Response(status, json={"error": "invalid_client"}))

    with pytest.raises(kind) as raised:
        await _call(auth)

    assert type(raised.value) is kind
    assert raised.value.status_code == status
    assert f"token mint failed for POST {_LOGGED_EXCHANGE_URL}" in str(raised.value)
    assert '"invalid_client"' in str(raised.value)
    _assert_unchained(raised.value, httpx2.HTTPStatusError)


@pytest.mark.parametrize(
    ("status", "headers", "retryable", "retry_after"),
    [
        pytest.param(httpx2.codes.SERVICE_UNAVAILABLE, {"Retry-After": "7"}, True, 7.0, id="503-retry-after"),
        pytest.param(httpx2.codes.TOO_MANY_REQUESTS, {"retry-after-ms": "1500"}, True, 1.5, id="429-retry-after-ms"),
        pytest.param(httpx2.codes.INTERNAL_SERVER_ERROR, {"Retry-After": "3"}, True, None, id="500-retry-after-unread"),
        pytest.param(httpx2.codes.NOT_IMPLEMENTED, {}, False, None, id="501"),
        pytest.param(httpx2.codes.BAD_REQUEST, {"Retry-After": "7"}, False, None, id="400"),
        pytest.param(httpx2.codes.UNAUTHORIZED, {"Retry-After": "7"}, False, None, id="401"),
        pytest.param(httpx2.codes.SERVICE_UNAVAILABLE, {"x-should-retry": "false"}, False, None, id="503-said-false"),
        pytest.param(httpx2.codes.CONFLICT, {"x-should-retry": " True "}, True, None, id="409-said-true"),
        pytest.param(httpx2.codes.UNAUTHORIZED, {"x-should-retry": "true"}, True, None, id="401-said-true"),
    ],
)
async def test_a_token_endpoints_status_is_retryable_as_the_default_retry_policy_judges_it(
    status: int, headers: dict[str, str], *, retryable: bool, retry_after: float | None
) -> None:
    """Say ``retryable`` when the default retry policy would re-send the token endpoint's status.

    The endpoint's ``x-should-retry`` decides, read as the policy reads it, else the policy's ``statuses``. A 401, a
    403 or another 4xx it does not mark is the credential's or the exchange's own fault, which sending again cannot
    cure. ``retry_after`` is a 429's or a 503's ``Retry-After``, which no other status gives a meaning.
    """
    with pytest.raises(UpstreamStatusError) as raised:
        await _call(_MintsOver(lambda _r: httpx2.Response(status, headers=headers)))

    error = raised.value
    assert (error.retryable, error.retry_after, error.sent) == (retryable, retry_after, False)


async def test_a_failed_mint_keeps_the_token_url_secret_everywhere_it_can_be_read() -> None:
    """Keep the token URL's secret out of the error, its chain and its notes: a log of the traceback shows all three.

    httpx2's own ``raise_for_status()`` message names the URL as sent, secret and all.
    """
    with pytest.raises(UpstreamStatusError) as raised:
        await _call(_MintsOver(lambda _r: httpx2.Response(httpx2.codes.BAD_REQUEST)))

    rendered = "".join(traceback.format_exception(raised.value))
    assert "S3CR3T" not in rendered
    assert "client_secret=***" in rendered


class _Unread(httpx2.AsyncByteStream):
    """A body nothing has read yet."""

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"never read"


async def test_a_streamed_token_response_checked_before_it_was_read_has_no_snippet() -> None:
    """Build the status error without a body snippet when the mint checked a streamed response it never read."""
    request = httpx2.Request("POST", _EXCHANGE_URL)
    unread = httpx2.Response(httpx2.codes.BAD_REQUEST, stream=_Unread(), request=request)
    status_error = httpx2.HTTPStatusError("400", request=request, response=unread)

    with pytest.raises(UpstreamStatusError) as raised:
        await _call(_Raises(status_error))

    assert str(raised.value) == f"[_Raises] token mint failed for POST {_LOGGED_EXCHANGE_URL} (status=400)"


@pytest.mark.parametrize(
    "auth",
    [
        pytest.param(_MintsOver(lambda _r: httpx2.Response(httpx2.codes.OK, content=b"<html>")), id="not-json"),
        pytest.param(_MintsOver(lambda _r: httpx2.Response(httpx2.codes.OK, json={})), id="no-token-field"),
        pytest.param(_Raises(DecodeError("token response did not match")), id="a-codec-decode-error"),
    ],
)
async def test_an_unreadable_token_response_is_a_parse_error(auth: CachedTokenAuth) -> None:
    """Map a token response the mint could not read to ``ResponseParseError``, chained to what it raised."""
    with pytest.raises(ResponseParseError, match=r"^\[_\w+\] unreadable token response: ") as raised:
        await _call(auth)

    assert raised.value.__cause__ is None
    assert raised.value.__notes__


async def test_an_unreadable_token_response_without_a_message_names_the_error_type() -> None:
    """Name the exception type when the mint's failure has no message of its own."""
    with pytest.raises(ResponseParseError) as raised:
        await _call(_Raises(ValueError()))

    assert str(raised.value) == "[_Raises] unreadable token response: ValueError"


async def test_a_token_response_nested_too_deeply_is_a_parse_error() -> None:
    """Map a mint's ``RecursionError`` (``json.loads`` on a body nested past its stack) to ``ResponseParseError``.

    Its own message reports a stack size that varies by machine, so the message says ``nested too deeply`` instead.
    The mint raises it: how deep a body must be to overflow the parser's stack depends on the platform.
    """
    overflow = RecursionError("maximum recursion depth exceeded while decoding a JSON array from a unicode string")
    with pytest.raises(ResponseParseError) as raised:
        await _call(_Raises(overflow))

    assert str(raised.value) == "[_Raises] unreadable token response: nested too deeply"


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        pytest.param(b"<html>maintenance</html>", "Expecting value: line 1 column 1 (char 0)", id="not-json"),
        pytest.param(b'{"error": "temporarily_unavailable"}', "missing key 'access_token'", id="no-token-field"),
        pytest.param(
            b'{"access_token": ""}',
            "Minted takes a token that is not empty or blank: is the value it was read from set?",
            id="an-empty-token",
        ),
    ],
)
async def test_an_unreadable_token_response_from_a_mint_hop_names_its_request(body: bytes, detail: str) -> None:
    """Name the request whose response the mint could not read, its secret redacted, and the key it lacked.

    An empty ``access_token`` is unreadable too: ``Minted`` refuses it, so no call goes out with ``Bearer `` alone.
    """
    hosts: list[str] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        hosts.append(request.url.host)
        return httpx2.Response(httpx2.codes.OK, content=body)

    with pytest.raises(ResponseParseError) as raised:
        await _call(_FlowReadsJson(_EXCHANGE_URL), handle)

    error = raised.value
    assert str(error) == f"[_FlowReadsJson] unreadable token response for POST {_LOGGED_EXCHANGE_URL}: {detail}"
    assert (error.method, error.url) == ("POST", _LOGGED_EXCHANGE_URL)
    assert hosts == ["auth.example.test"], "only the token hop was sent, never the call"


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(OSError("no route to host"), id="a-bare-oserror"),
        pytest.param(httpx2.ConnectError("refused"), id="an-httpx2-error-without-a-request"),
    ],
)
async def test_a_mint_failure_that_names_no_request_names_the_token_endpoint(exc: Exception) -> None:
    """Name the endpoint generically when the failure carries no request to name."""
    with pytest.raises(TransportError, match=r"^\[_Raises\] token endpoint \(token mint\): ") as raised:
        await _call(_Raises(exc))

    _assert_unchained(raised.value, type(exc))


async def test_a_client_error_from_a_mint_is_raised_as_it_is() -> None:
    """Pass a ``ClientError`` the mint raised itself (a refused credential rotation) through unchanged."""
    refusal = ClientConfigurationError("rotating credentials", source="Provider")

    with pytest.raises(ClientConfigurationError) as raised:
        await _call(_Raises(refusal))

    assert raised.value is refusal


async def test_a_bug_in_a_mint_propagates_as_itself() -> None:
    """Leave an exception outside the mapping alone: it is a bug in the mint, not a failure to report."""
    with pytest.raises(NotImplementedError, match="half-written mint"):
        await _call(_Raises(NotImplementedError("half-written mint")))


class _EndsWith(CachedTokenAuth):
    """A mint that sends one hop, then yields *step* where its ``Minted`` goes."""

    def __init__(self, step: object) -> None:
        """End the mint with *step*."""
        super().__init__()
        self._step = step

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield httpx2.Request("POST", f"https://{_API_HOST}/token")
        yield cast("Minted[str]", self._step)


def _recorded(paths: list[str]) -> Callable[[httpx2.Request], httpx2.Response]:
    """Answer every request 200, recording its path in *paths*."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        return httpx2.Response(httpx2.codes.OK)

    return handle


@pytest.mark.parametrize(
    ("step", "got"),
    [("t0k3n", "str"), (("t0k3n", 3600.0), "tuple"), (None, "NoneType")],
    ids=["token", "tuple", "none"],
)
async def test_a_mint_that_ends_with_no_minted_is_refused_by_what_it_yielded(step: object, got: str) -> None:
    """Refuse a step that is no request and no ``Minted``, by its type alone; it was an ``AttributeError`` (E3)."""
    sent: list[str] = []
    message = (
        r"^_EndsWith\.mint yields each request the exchange needs, then Minted\(token, lifetime\) "
        rf"\(got {got}\): wrap the token and the seconds it lives in Minted$"
    )
    with pytest.raises(TypeError, match=message) as raised:
        await _call(_EndsWith(step), _recorded(sent))

    assert "t0k3n" not in str(raised.value)
    assert sent == ["/token"], "the call is never sent"


async def test_a_hop_to_a_relative_url_is_refused_naming_the_mint() -> None:
    """Refuse a hop with no scheme and host, which httpx2 refused as a bare ``ValueError`` (E3), its secret redacted."""
    sent: list[str] = []
    message = (
        r"^_FlowReadsJson\.mint yielded a request to a relative URL, token\?client_secret=\*\*\*: a hop needs an "
        r"absolute URL, since it is sent as it is, not joined onto base_url"
    )
    with pytest.raises(ValueError, match=message) as raised:
        await _call(_FlowReadsJson("token?client_secret=S3CR3T"), _recorded(sent))

    assert "S3CR3T" not in str(raised.value)
    assert sent == []


class _ReadsTheLifetime(CachedTokenAuth):
    """A mint that hands ``Minted`` the token response's ``expires_in``, and the rotation check its refresh token."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        response = yield httpx2.Request("POST", _EXCHANGE_URL)
        body = response.json()
        self.reject_credential_rotation(body.get("refresh_token"), "k3y", setting="API_KEY")
        yield Minted(body["access_token"], body.get("expires_in"))


#: The token URL as an unreadable response's message names it, as a pattern.
_LOGGED_EXCHANGE_PATTERN = r"https://auth\.example\.test/token\?client_secret=\*\*\*"


@pytest.mark.parametrize(
    ("fields", "detail"),
    [
        pytest.param({"expires_in": 0}, r"Minted\(lifetime=\) takes .* above 0 \(got 0\)", id="not-above-0"),
        pytest.param({"expires_in": "3600"}, r"Minted\(lifetime=\) takes .* above 0 \(got str\)", id="text"),
        pytest.param({"expires_in": None}, r"Minted\(lifetime=\) takes .* above 0 \(got NoneType\)", id="null"),
        pytest.param({}, r"Minted\(lifetime=\) takes .* above 0 \(got NoneType\)", id="missing"),
        pytest.param(
            {"expires_in": 3600, "refresh_token": 7},
            r"returned= and configured= take the two credentials as str",
            id="refresh-token",
        ),
    ],
)
async def test_what_the_token_host_sent_that_headgate_refuses_is_an_unreadable_token_response(
    fields: dict[str, object], detail: str
) -> None:
    """Fail the mint as an unreadable token response naming its hop when ``Minted`` or the rotation check refuses it.

    A lifetime that is no number, ``null`` above all, is what the token host sent, as one not above 0 is: raised as
    the mint's own ``TypeError``, it was neither shared with the calls waiting for the mint nor answered with a token
    still held.
    """
    body = {"access_token": "t", **fields}
    message = rf"^\[_ReadsTheLifetime\] unreadable token response for POST {_LOGGED_EXCHANGE_PATTERN}: {detail}"
    with pytest.raises(ResponseParseError, match=message):
        await _call(_ReadsTheLifetime(), lambda _request: httpx2.Response(httpx2.codes.OK, json=body))


class _ThreeHops(CachedTokenAuth):
    """A mint that takes three requests through the client's own stack."""

    hops = 3

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        del request
        for hop in range(self.hops):
            yield httpx2.Request("GET", f"https://login.example.test/step/{hop}")
        yield Minted("t", math.inf)


def _hopping_client(max_redirects: int) -> tuple[Client, FakeTransport]:
    """Return a client minting through :class:`_ThreeHops` with *max_redirects*, and its network."""
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    for hop in range(_ThreeHops.hops):
        fake.reply("GET", f"/step/{hop}", 200)
    auth = _ThreeHops()
    http = HttpOptions(transport=fake, max_redirects=max_redirects)
    return Client(base_url="https://api.example.test/v1", auth=auth, http=http), fake


async def test_a_mints_hops_count_toward_max_redirects() -> None:
    """Refuse a call whose mint takes more hops than ``max_redirects``: httpx2 keeps one history for both."""
    client, fake = _hopping_client(_ThreeHops.hops - 1)

    with pytest.raises(TransportError, match="Exceeded maximum allowed redirects"):
        await client.get("x", expect=nothing)

    assert len(fake.calls_to("GET", "/v1/x")) == 0


async def test_a_mint_within_max_redirects_completes() -> None:
    """Send the call once a mint of as many hops as ``max_redirects`` allows has finished."""
    client, fake = _hopping_client(_ThreeHops.hops)

    await client.get("x", expect=nothing)

    assert len(fake.calls) == _ThreeHops.hops + 1


class _Streamed(httpx2.AsyncByteStream):
    """A body delivered as the network delivers it: unread until something iterates it."""

    def __init__(self, *chunks: bytes) -> None:
        """Deliver *chunks* in order."""
        self._chunks = chunks

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _DropsMidBody(httpx2.AsyncByteStream):
    """A body whose connection drops after its first chunk."""

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{"
        msg = "connection dropped"
        raise httpx2.ReadError(msg)


def _token_host(body: httpx2.AsyncByteStream) -> Callable[[httpx2.Request], httpx2.Response]:
    """Answer the hop to ``/token`` with *body*, streamed, and every API call with a 200 echoing its bearer."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(httpx2.codes.OK, stream=body, headers={"Content-Type": "application/json"})
        return httpx2.Response(httpx2.codes.OK, text=request.headers.get("Authorization", ""))

    return handle


async def test_a_mint_is_handed_its_hops_body_read() -> None:
    """Hand the flow its hop's response already read, so ``response.json()`` works on a streamed body."""
    async with _api(_FlowReadsJson(), _token_host(_Streamed(b'{"access_', b'token": "t-1"}'))) as client:
        bearer = await client.get("series", expect=as_bytes)

    assert bearer == b"Bearer t-1"


async def test_an_oversized_token_response_is_refused_as_too_large() -> None:
    """Refuse a hop's body past the 1 MiB mint cap as ``ResponseTooLargeError`` naming the token mint."""
    chunk = b" " * (64 * 1024)
    chunks = [chunk] * (_MAX_MINT_RESPONSE_BYTES // len(chunk) + 1)
    with pytest.raises(ResponseTooLargeError, match=r"\(token mint\)") as raised:
        await _call(_FlowReadsJson(), _token_host(_Streamed(*chunks)))

    error = raised.value
    assert (error.source, error.method, error.url) == (
        "_FlowReadsJson",
        "POST",
        f"https://{_API_HOST}/token (token mint)",
    )


async def test_a_token_response_is_capped_after_decompression() -> None:
    """Count a gzip hop's decompressed bytes, so a small compressed body that inflates past the cap is refused."""
    bomb = gzip.compress(b"\0" * (_MAX_MINT_RESPONSE_BYTES + 1))

    def handle(request: httpx2.Request) -> httpx2.Response:
        """Answer the token hop with the compressed body."""
        headers = {"Content-Type": "application/json", "Content-Encoding": "gzip"}
        return httpx2.Response(httpx2.codes.OK, stream=_Streamed(bomb), headers=headers, request=request)

    assert len(bomb) < _MAX_MINT_RESPONSE_BYTES
    with pytest.raises(ResponseTooLargeError, match=r"\(token mint\)"):
        await _call(_FlowReadsJson(), handle)


async def test_a_token_response_whose_connection_drops_is_a_transport_error() -> None:
    """Map a failure reading a hop's body through ``mint_error``, naming the token endpoint."""
    with pytest.raises(
        TransportError, match=r"^\[_FlowReadsJson\] POST https://api\.example\.test/token \(token mint\)"
    ):
        await _call(_FlowReadsJson(), _token_host(_DropsMidBody()))


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(httpx2.ResponseNotRead(), id="a-response-not-read"),
        pytest.param(httpx2.StreamConsumed(), id="a-stream-read-twice"),
        pytest.param(httpx2.CookieConflict("two cookies named session"), id="a-cookie-conflict"),
    ],
)
async def test_a_misread_token_response_is_a_parse_error(exc: Exception) -> None:
    """Map what httpx2 raises for a response handled out of order, or an ambiguous cookie, to ``ResponseParseError``."""
    with pytest.raises(ResponseParseError, match=r"^\[_Raises\] unreadable token response: ") as raised:
        await _call(_Raises(exc))

    _assert_unchained(raised.value, type(exc))


#: The client's timeouts in the timeout tests, every phase longer than their deadline.
_CALL_TIMEOUTS = Timeouts(connect=11.0, read=22.0, write=13.0, pool=14.0)
#: The deadline in the timeout tests, shorter than every phase of :data:`_CALL_TIMEOUTS`.
_SHORT_DEADLINE = 2.5
#: The timeouts a hop sets for itself in the timeout tests.
_HOP_TIMEOUTS = {"connect": 1.0, "read": 1.0, "write": 1.0, "pool": 1.0}


#: The product token the hop tests' client sends before headgate's own ``User-Agent``.
_PRODUCT = "shop-sync/1.4"


class _OneHop(CachedTokenAuth):
    """A mint of one hop, built with *extensions* and *headers*, whose response is the token itself."""

    def __init__(self, extensions: dict[str, object] | None = None, headers: dict[str, str] | None = None) -> None:
        """Build the hop with *extensions* and *headers*."""
        super().__init__()
        self._extensions = extensions or {}
        self._headers = headers or {}

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        hop = httpx2.Request("POST", f"https://{_API_HOST}/token", headers=self._headers, extensions=self._extensions)
        response = yield hop
        yield Minted(response.text, 3600.0)


class _OwnExchange(Auth):
    """An auth of one's own whose flow sends a token request of its own first, built as :class:`_OneHop`'s hop is."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(
        self,
        extensions: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        url: str = f"https://{_API_HOST}/token",
    ) -> None:
        """Build the token request to *url* with *extensions* and *headers*."""
        self._extensions = extensions or {}
        self._headers = headers or {}
        self._url = url

    @override
    def credential_identity(self) -> bytes:
        return b"own-exchange"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        hop = httpx2.Request("POST", self._url, headers=self._headers, extensions=self._extensions)
        response = yield hop
        request.headers["Authorization"] = f"Bearer {(await response.aread()).decode()}"
        yield request


#: Each kind of hop an auth flow sends to acquire its credential: a mint's, and an auth's own token exchange.
_HOPS = pytest.mark.parametrize("hopping", [_OneHop, _OwnExchange], ids=["mint", "own-exchange"])


async def _sent(auth: Auth, *, deadline: float | None = None) -> dict[str, tuple[object, str | None]]:
    """Make one call through *auth* under *deadline*; return the timeouts and ``User-Agent`` of each path it sent."""
    seen: dict[str, tuple[object, str | None]] = {}

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen[request.url.path] = (request.extensions.get("timeout"), request.headers.get("user-agent"))
        return httpx2.Response(httpx2.codes.OK, text="t")

    client = Client(
        base_url=f"https://{_API_HOST}",
        auth=auth,
        policy=CallPolicy(retry=RetryPolicy(attempts=1), deadline=None, timeout=_CALL_TIMEOUTS),
        http=HttpOptions(transport=httpx2.MockTransport(handle), user_agent=_PRODUCT),
    )
    async with client:
        # Per call: a client whose own timeouts outlast its deadline is refused when it is built.
        await client.get("series", expect=as_bytes, deadline=deadline)
    return seen


@_HOPS
async def test_a_hop_takes_the_calls_timeouts(hopping: type[_OneHop | _OwnExchange]) -> None:
    """Send a hop that sets no timeout with the call's, so a token host that never answers cannot hang the call.

    An auth's own token exchange went out with none: with ``deadline=None``, nothing bounded it.
    """
    timeouts, _ = (await _sent(hopping()))["/token"]

    assert timeouts == {"connect": 11.0, "read": 22.0, "write": 13.0, "pool": 14.0}


@_HOPS
async def test_a_hops_timeouts_are_cut_to_the_calls_deadline(hopping: type[_OneHop | _OwnExchange]) -> None:
    """Cut every phase of a hop's timeouts to the time the call's deadline leaves."""
    timeouts, _ = (await _sent(hopping(), deadline=_SHORT_DEADLINE))["/token"]

    assert isinstance(timeouts, dict)
    assert set(timeouts) == {"connect", "read", "write", "pool"}
    assert all(0 < limit <= _SHORT_DEADLINE for limit in timeouts.values())


@_HOPS
async def test_a_hop_that_sets_its_own_timeouts_keeps_them(hopping: type[_OneHop | _OwnExchange]) -> None:
    """Keep the timeouts a hop was built with, rather than the call's."""
    timeouts, _ = (await _sent(hopping({"timeout": _HOP_TIMEOUTS})))["/token"]

    assert timeouts == _HOP_TIMEOUTS


@_HOPS
async def test_a_hop_carries_the_calls_user_agent(hopping: type[_OneHop | _OwnExchange]) -> None:
    """Send a hop with the ``User-Agent`` the call carries, the client's, which httpx2 adds only to a call's request.

    A hop went out with none: a provider that refuses a request without one (GitHub's API) refused the mint.
    """
    sent = await _sent(hopping())

    _, agent = sent["/token"]
    assert agent == sent["/series"][1]
    assert agent is not None
    assert agent.startswith(f"{_PRODUCT} headgate/")


@_HOPS
async def test_a_hop_that_sets_its_own_user_agent_keeps_it(hopping: type[_OneHop | _OwnExchange]) -> None:
    """Keep the ``User-Agent`` a hop was built with, rather than the call's."""
    _, agent = (await _sent(hopping(headers={"User-Agent": "token-client/2"})))["/token"]

    assert agent == "token-client/2"


async def test_an_auths_own_exchange_to_a_relative_url_is_refused_naming_the_flow() -> None:
    """Refuse an exchange with no scheme and host as a mint's hop is, naming the flow, before anything is sent.

    The credential guard refused it as httpx2's bare ``ValueError: URL must be absolute to have an origin``.
    """
    message = r"^_OwnExchange\.async_auth_flow yielded a request to a relative URL, token: a hop needs an absolute URL"
    with pytest.raises(ValueError, match=message):
        await _sent(_OwnExchange(url="token"))


async def test_an_auths_own_exchange_that_cannot_connect_is_named_as_an_exchange() -> None:
    """Name an own exchange's network failure for the auth class and its request, as an exchange, not a token mint."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return _refused(request)
        return httpx2.Response(httpx2.codes.OK)

    client = _api(_OwnExchange(), handle)
    with pytest.raises(TransportError) as raised:
        async with client:
            await client.get("series", expect=as_bytes)

    assert str(raised.value) == f"[_OwnExchange] POST https://{_API_HOST}/token (token exchange): connection refused"
    assert failures(client, _API_HOST) == 0


class _Tracked(httpx2.AsyncByteStream):
    """A token response body that records whether it was closed."""

    def __init__(self) -> None:
        """Open."""
        self.closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{}"

    @override
    async def aclose(self) -> None:
        self.closed = True


async def test_a_token_response_refused_by_its_length_closes_its_stream() -> None:
    """Close a hop's network stream refused by its ``Content-Length`` unread, or its pooled connection leaks."""
    body = _Tracked()

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(
                httpx2.codes.OK, stream=body, headers={"Content-Length": str(_MAX_MINT_RESPONSE_BYTES + 1)}
            )
        return httpx2.Response(httpx2.codes.OK)

    with pytest.raises(ResponseTooLargeError, match=r"\(token mint\)"):
        await _call(_FlowReadsJson(), handle)

    assert body.closed


async def test_a_mint_hops_network_failure_names_the_token_endpoint_not_the_api_call() -> None:
    """Report a ``mint`` hop that cannot connect as the token endpoint's failure, named for the auth class.

    httpx2 raises the hop's error outside the auth flow, so the client maps it, as a mint's failure, not the call's.
    """

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return _refused(request)
        return httpx2.Response(httpx2.codes.OK)

    client = _api(_FlowReadsJson(), handle)
    with pytest.raises(TransportError) as raised:
        async with client:
            await client.get("series", expect=as_bytes)

    assert str(raised.value) == f"[_FlowReadsJson] POST https://{_API_HOST}/token (token mint): connection refused"
    assert failures(client, _API_HOST) == 0
