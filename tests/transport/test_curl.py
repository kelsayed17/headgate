# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``AsyncCurlTransport``: a curl response comes back as the httpx2 response a native transport would give.

Most tests replace ``curl_cffi``'s ``AsyncSession`` with a recording double; the ``TestRealCurl`` tests drive real curl
against a local HTTP server, for the behavior only libcurl itself can show (decompression, aborting a transfer).
"""

from __future__ import annotations

import annotationlib
import asyncio
import gzip
import importlib
import inspect
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

import anysqlite
import certifi
import httpx2
import pytest
from curl_cffi import AsyncCurl, CurlECode, CurlHttpVersion, CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests import Response as CurlResponse
from curl_cffi.requests.exceptions import RequestException
from hishel import AsyncSqliteStorage
from hishel.httpx2 import AsyncCacheTransport

import headgate.curl
from headgate import CallPolicy, Client, HttpCache, HttpOptions, Rate, RetryPolicy, _curl, nothing
from headgate._core import CallContext
from headgate.cache._transport import served_from_cache
from headgate.curl import AsyncCurlTransport
from headgate.retry._policy import RETRY_POLICY
from tests.security._servers import serving

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Mapping

_URL = "https://example.test/"
_CREATED = 201
_CONNECT_TIMEOUT = 2.0
_READ_TIMEOUT = 7.0
_PLAIN = b"already plain"
_CLOSE_DEADLINE = 5.0
_LATE = 2.0
_PROXY = "http://proxy.example.test:3128"
#: No curl options: what the transport takes when given none.
_NO_OPTIONS: Final[Mapping[CurlOpt, object]] = MappingProxyType({})


class _Headers:
    """The ``raw`` view of ``curl_cffi``'s headers, the only part the transport reads."""

    def __init__(self, raw: list[tuple[bytes, bytes | None]]) -> None:
        self.raw = raw


class _CurlResponse:
    """The slice of a streamed ``curl_cffi.requests.Response`` the transport reads."""

    def __init__(
        self,
        *,
        status: int = 200,
        headers: list[tuple[bytes, bytes | None]] | None = None,
        chunks: list[bytes] | None = None,
        failure: RequestException | None = None,
    ) -> None:
        self.status_code = status
        self.headers = _Headers(headers or [])
        self.reason = "OK"
        self.infos: dict[str, Any] = {}
        self.http_version: int = CurlHttpVersion.V2_0
        # The transfer, which runs until the response is closed.
        self.astream_task: asyncio.Task[object] | None = asyncio.create_task(asyncio.Event().wait())
        self._chunks = chunks or []
        self._failure = failure

    async def aiter_content(self) -> AsyncIterator[bytes]:
        """Yield the body's chunks, then raise the configured mid-body failure, if any."""
        for chunk in self._chunks:
            yield chunk
        if self._failure is not None:
            raise self._failure


class _Session:
    """Stand in for ``curl_cffi``'s ``AsyncSession``, recording what it was built and called with."""

    def __init__(self, **kwargs: object) -> None:
        self.init: dict[str, Any] = kwargs
        self.calls: list[dict[str, Any]] = []
        self.respond: Callable[[], _CurlResponse] = _CurlResponse
        self.failure: RequestException | None = None
        self.closed = False

    async def request(self, **kwargs: object) -> _CurlResponse:
        """Record the call and return a fresh response, or raise the configured failure."""
        self.calls.append(kwargs)
        if self.failure is not None:
            raise self.failure
        return self.respond()

    async def close(self) -> None:
        """Record the close."""
        self.closed = True


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> list[_Session]:
    """Replace ``AsyncSession`` with :class:`_Session` and return every session built."""
    made: list[_Session] = []

    def build(**kwargs: object) -> _Session:
        made.append(_Session(**kwargs))
        return made[-1]

    monkeypatch.setattr(_curl, "_Session", build)
    return made


def _transport(
    sessions: list[_Session], *, default_headers: bool = False, curl_options: Mapping[CurlOpt, object] = _NO_OPTIONS
) -> tuple[AsyncCurlTransport, _Session]:
    """Build a transport over a recording session and return both."""
    transport = AsyncCurlTransport(impersonate="chrome", default_headers=default_headers, curl_options=curl_options)
    return transport, sessions[-1]


async def _get(transport: httpx2.AsyncBaseTransport, limits: httpx2.Timeout | None = None) -> httpx2.Response:
    """Send one GET through *transport* (with httpx2's default timeouts unless *limits*) and return the response."""
    async with httpx2.AsyncClient(transport=transport, timeout=limits or httpx2.Timeout(5.0)) as client:
        return await client.get(_URL)


def test_the_public_module_reexports_the_transport() -> None:
    """Expose the transport as ``headgate.curl.AsyncCurlTransport``."""
    assert headgate.curl.AsyncCurlTransport is _curl.AsyncCurlTransport
    assert headgate.curl.__all__ == ["AsyncCurlTransport"]


def test_import_without_curl_cffi_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the import with a message naming ``headgate[curl]`` when ``curl_cffi`` is missing."""
    monkeypatch.setitem(sys.modules, "curl_cffi", None)
    monkeypatch.delitem(sys.modules, "headgate._curl")
    with pytest.raises(ImportError, match=r"headgate\[curl\]"):
        importlib.import_module("headgate._curl")


def test_the_session_ignores_the_ambient_proxy_keeps_no_cookie_and_follows_no_redirect(
    sessions: list[_Session],
) -> None:
    """Build the curl session so the stack above sees every hop, status and cookie itself."""
    _, session = _transport(sessions, curl_options={CurlOpt.FRESH_CONNECT: True})
    assert session.init["curl_options"][CurlOpt.FRESH_CONNECT] is True
    assert session.init["curl_options"][CurlOpt.NOPROXY] == "*"
    assert session.init["allow_redirects"] is False
    assert session.init["trust_env"] is False
    assert session.init["discard_cookies"] is True
    assert session.init["impersonate"] == "chrome"


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        pytest.param(AsyncSession, "pop_curl", id="AsyncSession.pop_curl"),
        pytest.param(AsyncSession, "release_curl", id="AsyncSession.release_curl"),
        pytest.param(AsyncSession, "acurl", id="AsyncSession.acurl"),
        pytest.param(AsyncSession(), "pool", id="AsyncSession().pool"),
        pytest.param(AsyncSession(), "debug", id="AsyncSession().debug"),
        pytest.param(AsyncCurl, "remove_handle", id="AsyncCurl.remove_handle"),
        pytest.param(CurlResponse(), "astream_task", id="Response().astream_task"),
    ],
)
def test_the_curl_cffi_internals_the_transport_overrides_or_reads_exist(owner: object, name: str) -> None:
    """Fail by name when a ``curl_cffi`` release renames an internal the transport relies on.

    A renamed hook would not raise: the override would go uncalled, and the fix it carries would silently stop working.
    """
    assert hasattr(owner, name), f"curl_cffi no longer has {name}; AsyncCurlTransport relies on it"


@pytest.mark.parametrize("value", [True, 1])
def test_curl_following_redirects_itself_is_refused(sessions: list[_Session], value: object) -> None:
    """Refuse ``CurlOpt.FOLLOWLOCATION``: curl would follow a redirect below every hook, the credential guard too."""
    with pytest.raises(ValueError, match="FOLLOWLOCATION"):
        _transport(sessions, curl_options={CurlOpt.FOLLOWLOCATION: value})
    assert sessions == []


@pytest.mark.parametrize("option", [CurlOpt.URL, CurlOpt.CURLU], ids=["URL", "CURLU"])
def test_curl_sending_every_request_to_one_url_is_refused(sessions: list[_Session], option: CurlOpt) -> None:
    """Refuse ``CurlOpt.URL`` and ``CURLU``: curl would send every request there, past every hook and the guard."""
    with pytest.raises(ValueError, match=r"must not set CurlOpt\.URL or CurlOpt\.CURLU"):
        _transport(sessions, curl_options={option: "http://127.0.0.1:6379/"})
    assert sessions == []


@pytest.mark.parametrize(
    ("option", "value"),
    [
        (CurlOpt.HTTPHEADER, [b"Authorization: Bearer s3cret"]),
        (CurlOpt.HTTP3_HTTPHEADER, [b"Authorization: Bearer s3cret"]),
        (CurlOpt.COOKIE, "session=s3cret"),
        (CurlOpt.USERPWD, "user:s3cret"),
        (CurlOpt.USERNAME, "user"),
        (CurlOpt.PASSWORD, "s3cret"),
        (CurlOpt.XOAUTH2_BEARER, "s3cret"),
    ],
    ids=lambda case: case.name if isinstance(case, CurlOpt) else "",
)
def test_curl_sending_a_header_or_credential_with_every_request_is_refused(
    sessions: list[_Session], option: CurlOpt, value: object
) -> None:
    """Refuse a header list or a credential in ``curl_options``: curl adds it to every request below every hook.

    It reached every origin a redirect led to, past the credential guard that drops a credential there, and the
    redaction of secrets; a header list also added its lines to each request's own, a second ``Authorization`` beside
    the auth's.
    """
    with pytest.raises(
        ValueError, match=rf"must not set CurlOpt\.{option.name}: .* HttpOptions\(headers=\.\.\.\)"
    ) as caught:
        _transport(sessions, curl_options={option: value})
    assert "s3cret" not in str(caught.value)
    assert sessions == []


@pytest.mark.parametrize("value", [1, 2, True], ids=["optional", "required", "true"])
def test_curl_reading_a_netrc_is_refused(sessions: list[_Session], value: object) -> None:
    """Refuse ``CurlOpt.NETRC``: curl adds a ``.netrc`` password below every hook, a ``default`` entry's anywhere."""
    with pytest.raises(ValueError, match=r"must not set CurlOpt\.NETRC: .* HttpOptions\(headers=\.\.\.\)"):
        _transport(sessions, curl_options={CurlOpt.NETRC: value, CurlOpt.NETRC_FILE: "/dev/null"})
    assert sessions == []


def test_curl_ignoring_a_netrc_is_taken(sessions: list[_Session]) -> None:
    """Take ``CurlOpt.NETRC`` set to 0, ``CURL_NETRC_IGNORED``, which reads no ``.netrc``: curl's own default."""
    _, session = _transport(sessions, curl_options={CurlOpt.NETRC: 0})
    assert session.init["curl_options"][CurlOpt.NETRC] == 0


@pytest.mark.parametrize("value", [0, False, 2, -2], ids=["unified", "false", "two", "minus-two"])
def test_curl_sending_a_requests_headers_to_its_proxy_is_refused(sessions: list[_Session], value: object) -> None:
    """Refuse ``CurlOpt.HEADEROPT`` with bit 0 clear (``CURLHEADER_UNIFIED``): curl sends the headers to the proxy too.

    Its credentials, an auth's ``Authorization`` among them, then went in the ``CONNECT`` that opens the tunnel, which
    the proxy, and anyone between, reads. libcurl reads the option as a bit mask, so 2 and -2 are unified too.
    """
    with pytest.raises(ValueError, match=r"must not set CurlOpt\.HEADEROPT to anything but CURLHEADER_SEPARATE \(1\)"):
        _transport(sessions, curl_options={CurlOpt.PROXY: _PROXY, CurlOpt.HEADEROPT: value})
    assert sessions == []


def test_curl_keeping_a_requests_headers_from_its_proxy_is_taken(sessions: list[_Session]) -> None:
    """Take ``CurlOpt.HEADEROPT`` set to 1, ``CURLHEADER_SEPARATE``, which keeps them from the proxy: curl's default."""
    _, session = _transport(sessions, curl_options={CurlOpt.PROXY: _PROXY, CurlOpt.HEADEROPT: 1})
    assert session.init["curl_options"][CurlOpt.HEADEROPT] == 1


def test_a_proxy_credential_is_taken(sessions: list[_Session]) -> None:
    """Take a proxy's user and password in ``curl_options``: they go to the one proxy, never to an origin."""
    _, session = _transport(sessions, curl_options={CurlOpt.PROXY: _PROXY, CurlOpt.PROXYUSERPWD: "user:pass"})
    assert session.init["curl_options"][CurlOpt.PROXYUSERPWD] == "user:pass"


@pytest.mark.parametrize("count", [0, -1])
def test_fewer_than_one_connection_is_refused(sessions: list[_Session], count: int) -> None:
    """Refuse a connection count below 1, on which curl_cffi never finishes building its session, before building it."""
    with pytest.raises(ValueError, match=rf"^max_connections= takes a number of curl handles, .* \(got {count}\)$"):
        AsyncCurlTransport(impersonate="chrome", max_connections=count)
    assert sessions == []


@pytest.mark.parametrize(
    ("key", "got"),
    [("FRESH_CONNECT", "'FRESH_CONNECT', of type str"), (int(CurlOpt.FRESH_CONNECT), "74, of type int")],
    ids=["name", "number"],
)
def test_a_curl_option_that_is_not_a_curl_opt_is_refused(sessions: list[_Session], key: object, got: str) -> None:
    """Refuse a key that is not a ``CurlOpt``, before building the session: a name failed at the first request."""
    with pytest.raises(TypeError, match=rf"^curl_options= takes a mapping of CurlOpt to values \(got the key {got}\)$"):
        AsyncCurlTransport(impersonate="chrome", curl_options=cast("Any", {key: True}))
    assert sessions == []


def test_the_curl_options_are_a_mapping_empty_by_default(sessions: list[_Session]) -> None:
    """Take a mapping of options to any value, empty when left out, and refuse ``None``, as every mapping option does.

    They were the one mapping that defaulted to ``None`` rather than empty, and the one ``Any`` in the surface.
    """
    signature = inspect.signature(AsyncCurlTransport, annotation_format=annotationlib.Format.STRING)
    parameter = signature.parameters["curl_options"]

    assert parameter.annotation == "Mapping[CurlOpt, object]"
    assert parameter.default == {}
    _transport(sessions)
    assert sessions[-1].init["curl_options"][CurlOpt.NOPROXY] == "*"
    message = r"^curl_options= takes a mapping of CurlOpt to values \(got NoneType\): leave it out for none$"
    with pytest.raises(TypeError, match=message):
        AsyncCurlTransport(impersonate="chrome", curl_options=cast("Any", None))


def test_curl_told_not_to_follow_redirects_is_accepted(sessions: list[_Session]) -> None:
    """Accept a ``CurlOpt.FOLLOWLOCATION`` that says what the transport does anyway: follow nothing."""
    _, session = _transport(sessions, curl_options={CurlOpt.FOLLOWLOCATION: False})
    assert session.init["curl_options"][CurlOpt.FOLLOWLOCATION] is False


async def test_each_send_reads_the_body_stream_again(sessions: list[_Session]) -> None:
    """Read the body from the request's stream on every send, so a one-shot body sent twice fails, as on the wire."""

    async def body() -> AsyncIterator[bytes]:
        yield b"a"
        yield b"b"

    transport, session = _transport(sessions)
    request = httpx2.Request("POST", _URL, content=body())
    await transport.handle_async_request(request)

    with pytest.raises(httpx2.StreamConsumed):
        await transport.handle_async_request(request)
    assert [call["data"] for call in session.calls] == [b"ab"]


def test_the_trust_store_is_certifis_whatever_the_environment_says(sessions: list[_Session]) -> None:
    """Verify TLS against certifi's bundle, which no environment variable can replace, as ``trust_env=False`` promises.

    ``curl_cffi`` takes the bundle ``REQUESTS_CA_BUNDLE`` or ``CURL_CA_BUNDLE`` names, and its handles fall back to one
    ``SSL_CERT_FILE`` names; a ``curl_options`` entry is set on every request after those.
    """
    _, session = _transport(sessions)
    options = session.init["curl_options"]
    assert options[CurlOpt.CAINFO] == options[CurlOpt.PROXY_CAINFO] == certifi.where()


def test_a_callers_own_trust_store_is_kept(sessions: list[_Session]) -> None:
    """Keep a ``CurlOpt.CAINFO`` the caller set, over certifi's bundle."""
    _, session = _transport(sessions, curl_options={CurlOpt.CAINFO: "/etc/ssl/corp.pem"})
    assert session.init["curl_options"][CurlOpt.CAINFO] == "/etc/ssl/corp.pem"


def test_an_explicit_proxy_is_used_for_every_host(sessions: list[_Session]) -> None:
    """Send through a ``CurlOpt.PROXY`` the caller set, for every host, instead of bypassing it with ``NOPROXY="*"``."""
    _, session = _transport(sessions, curl_options={CurlOpt.PROXY: _PROXY})
    assert session.init["curl_options"][CurlOpt.NOPROXY] == ""


def test_a_callers_own_noproxy_is_kept(sessions: list[_Session]) -> None:
    """Keep a ``CurlOpt.NOPROXY`` the caller set, over the transport's own."""
    _, session = _transport(sessions, curl_options={CurlOpt.PROXY: _PROXY, CurlOpt.NOPROXY: "internal.test"})
    assert session.init["curl_options"][CurlOpt.NOPROXY] == "internal.test"


async def test_a_request_goes_through_curl_and_comes_back_as_an_httpx_response(sessions: list[_Session]) -> None:
    """Send method, URL, body, headers and timeouts to curl, and map status, headers, body and version back."""
    transport, session = _transport(sessions)
    body = b'{"ok": true}'
    session.respond = lambda: _CurlResponse(
        status=_CREATED,
        headers=[(b"Content-Type", b"application/json"), (b"X-Empty", None)],
        chunks=[body],
    )
    timeout = httpx2.Timeout(_READ_TIMEOUT, connect=_CONNECT_TIMEOUT)
    async with httpx2.AsyncClient(transport=transport, timeout=timeout) as client:
        response = await client.post(f"{_URL}path?q=1", content=b"payload", headers={"X-Test": "1"})
    assert (response.status_code, response.content) == (_CREATED, body)
    assert response.headers["content-type"] == "application/json"
    assert response.headers["x-empty"] == ""
    assert response.http_version == "HTTP/2"
    assert response.reason_phrase == "OK"
    (call,) = session.calls
    assert call["method"] == "POST"
    assert call["url"] == f"{_URL}path?q=1"
    assert call["data"] == b"payload"
    assert call["stream"] is True
    assert call["timeout"] == (_CONNECT_TIMEOUT, _READ_TIMEOUT)
    assert (b"x-test", b"1") in [(k.lower(), v) for k, v in call["headers"].raw]


async def test_an_unknown_http_version_and_empty_reason_fall_back_to_httpxs_defaults(
    sessions: list[_Session],
) -> None:
    """Leave out the version and reason extensions when curl reports none, so httpx2's defaults apply."""
    transport, session = _transport(sessions)

    def respond() -> _CurlResponse:
        curl = _CurlResponse()
        curl.reason = ""
        curl.http_version = CurlHttpVersion.NONE
        return curl

    session.respond = respond
    response = await _get(transport)
    assert "http_version" not in response.extensions
    assert "reason_phrase" not in response.extensions
    assert response.reason_phrase == "OK"


@pytest.mark.parametrize(
    ("connect", "read", "expected"),
    [(None, None, None), (None, _READ_TIMEOUT, (0.0, _READ_TIMEOUT))],
)
async def test_an_unlimited_timeout_becomes_curls_no_limit(
    sessions: list[_Session], connect: float | None, read: float | None, expected: tuple[float, float] | None
) -> None:
    """Map a ``None`` timeout onto curl's own "no limit" instead of failing on ``None + float``."""
    transport, session = _transport(sessions)
    await _get(transport, limits=httpx2.Timeout(None, connect=connect, read=read))
    (call,) = session.calls
    assert call["timeout"] == expected


async def test_a_connect_limit_holds_beside_an_unlimited_read(sessions: list[_Session]) -> None:
    """Hand curl the connect limit beside a stall window no stream outlasts, for an event stream's unlimited reads.

    curl takes a connect limit only with a stall window, so an unlimited read dropped the connect limit too, and curl
    waited its own 300 seconds for a host that never answered, one attempt taking the whole deadline.
    """
    transport, session = _transport(sessions)
    await _get(transport, limits=httpx2.Timeout(None, connect=_CONNECT_TIMEOUT, read=None))
    (call,) = session.calls
    connect, stall = call["timeout"]
    assert (connect, stall >= 10**9) == (_CONNECT_TIMEOUT, True)


async def test_an_encoded_body_is_not_decoded_a_second_time(sessions: list[_Session]) -> None:
    """Drop ``Content-Encoding`` and ``Content-Length``: curl already decoded the body they describe."""
    transport, session = _transport(sessions)
    session.respond = lambda: _CurlResponse(
        headers=[(b"Content-Encoding", b"gzip"), (b"Content-Length", b"3"), (b"X-Kept", b"1")], chunks=[_PLAIN]
    )
    response = await _get(transport)
    assert response.content == _PLAIN
    assert "content-encoding" not in response.headers
    assert "content-length" not in response.headers
    assert response.headers["x-kept"] == "1"
    received = response.extensions["curl"]["response"].headers.raw
    assert (b"Content-Encoding", b"gzip") in received


async def test_an_unencoded_body_keeps_its_content_length(sessions: list[_Session]) -> None:
    """Keep ``Content-Length`` when the body was not encoded, since it then describes the bytes delivered."""
    transport, session = _transport(sessions)
    session.respond = lambda: _CurlResponse(headers=[(b"Content-Length", b"13")], chunks=[_PLAIN])
    response = await _get(transport)
    assert response.headers["content-length"] == str(len(_PLAIN))


async def test_a_cached_encoded_response_replays_without_a_decoding_error(sessions: list[_Session]) -> None:
    """Replay a cached gzip response as plain bytes: hishel stores the raw stream with the headers beside it."""
    transport, session = _transport(sessions)
    session.respond = lambda: _CurlResponse(
        headers=[(b"Content-Encoding", b"gzip"), (b"Cache-Control", b"max-age=60")], chunks=[_PLAIN]
    )
    connection = await anysqlite.connect(":memory:")
    storage = AsyncSqliteStorage(connection=connection)
    cache = AsyncCacheTransport(next_transport=transport, storage=storage)
    try:
        async with httpx2.AsyncClient(transport=cache) as client:
            first = await client.get(_URL)
            second = await client.get(_URL)
    finally:
        await storage.close()
        await connection.close()
    assert served_from_cache(second)
    assert first.content == second.content == _PLAIN
    assert len(session.calls) == 1


async def test_a_streamed_body_arrives_chunk_by_chunk_and_is_closed(sessions: list[_Session]) -> None:
    """Yield each curl chunk in order, skipping the empty one that opened the stream, then end the transfer."""
    transport, session = _transport(sessions)
    curl = _CurlResponse(chunks=[b"", b"ab", b"cd"])
    session.respond = lambda: curl
    async with httpx2.AsyncClient(transport=transport) as client, client.stream("GET", _URL) as response:
        assert [chunk async for chunk in response.aiter_raw()] == [b"ab", b"cd"]
    assert curl.astream_task is not None
    assert curl.astream_task.cancelled()


async def test_closing_a_response_early_ends_the_transfer(sessions: list[_Session]) -> None:
    """Cancel the transfer's task on close, so curl drops the handle instead of queuing the rest of the body."""
    transport, session = _transport(sessions)
    curl = _CurlResponse(chunks=[b"ab", b"cd"])
    session.respond = lambda: curl
    async with httpx2.AsyncClient(transport=transport) as client, client.stream("GET", _URL):
        pass
    assert curl.astream_task is not None
    assert curl.astream_task.cancelled()


async def test_closing_a_response_without_a_transfer_task_does_nothing_more(sessions: list[_Session]) -> None:
    """Close a response ``curl_cffi`` left without a transfer task, having nothing to cancel."""
    transport, session = _transport(sessions)
    curl = _CurlResponse(chunks=[_PLAIN])
    assert curl.astream_task is not None
    curl.astream_task.cancel()
    curl.astream_task = None
    session.respond = lambda: curl
    assert (await _get(transport)).content == _PLAIN


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        (CurlECode.RECV_ERROR, "Recv failure: Connection reset by peer", httpx2.ReadError),
        (CurlECode.PARTIAL_FILE, "transfer closed with outstanding read data", httpx2.RemoteProtocolError),
        (CurlECode.OPERATION_TIMEDOUT, "Operation too slow.", httpx2.ReadTimeout),
    ],
)
async def test_a_curl_error_mid_body_becomes_an_httpx_error(
    sessions: list[_Session], code: CurlECode, message: str, expected: type[httpx2.RequestError]
) -> None:
    """Raise a failure while streaming the body as the httpx2 error a native transport raises there."""
    transport, session = _transport(sessions)
    session.respond = lambda: _CurlResponse(chunks=[b"ab"], failure=RequestException(message, code))
    with pytest.raises(expected, match=message):
        await _get(transport)


async def test_default_headers_drop_httpxs_own_defaults_but_keep_one_the_caller_set(sessions: list[_Session]) -> None:
    """Leave the browser headers to curl's profile, except a header the caller set themselves."""
    transport, session = _transport(sessions, default_headers=True)
    async with httpx2.AsyncClient(transport=transport) as client:
        await client.get(_URL, headers={"Accept": "application/vnd.test+json"})
    (call,) = session.calls
    sent = {k.lower(): v for k, v in call["headers"].raw}
    assert b"user-agent" not in sent
    assert sent[b"accept"] == b"application/vnd.test+json"


@pytest.mark.parametrize(
    ("product", "kept"),
    [pytest.param(None, None, id="headgates-own-is-dropped"), pytest.param("app/1", "app/1", id="a-product-is-kept")],
)
async def test_default_headers_drop_headgates_own_user_agent(
    sessions: list[_Session], product: str | None, kept: str | None
) -> None:
    """Drop the ``User-Agent`` a client sends without a product token, so the profile's is sent; keep a chosen one."""
    transport, session = _transport(sessions, default_headers=True)
    client = Client(
        base_url="https://api.example.test",
        policy=CallPolicy(rate=Rate.per_second(1000)),
        http=HttpOptions(transport=transport, user_agent=product),
    )
    async with client:
        await client.get("x", expect=nothing)
    (call,) = session.calls
    sent = {k.lower(): v for k, v in call["headers"].raw}
    assert (sent[b"user-agent"].decode().partition(" ")[0] if b"user-agent" in sent else None) == kept


async def test_default_headers_leave_a_retried_request_as_the_cache_stores_it(sessions: list[_Session]) -> None:
    """Serve the second of two identical GETs from the cache, though the first was retried over curl's profile.

    httpx2's defaults, which the profile replaces, were deleted from the request itself, so its retry, the same
    request, reached the cache without the ``Accept`` it had, and its answer was stored where the next call, which
    sends it, never looked.
    """
    transport, session = _transport(sessions, default_headers=True)
    busy = iter([_CurlResponse(status=503)])
    session.respond = lambda: next(busy, None) or _CurlResponse()
    connection = await anysqlite.connect(":memory:")
    cache = HttpCache(storage=AsyncSqliteStorage(connection=connection), ttl=60)
    client = Client(
        base_url="https://api.example.test",
        policy=CallPolicy(rate=Rate.per_second(1000), cache=cache),
        http=HttpOptions(transport=transport),
    )
    try:
        async with client:
            await client.get("x", expect=nothing)
            await client.get("x", expect=nothing)
    finally:
        await connection.close()

    assert len(session.calls) == len(("503", "200")), "the second call was served from the cache"
    assert all(b"accept" not in {name.lower() for name, _ in call["headers"].raw} for call in session.calls)


async def test_without_default_headers_httpxs_defaults_are_sent(sessions: list[_Session]) -> None:
    """Send httpx2's own default headers when the profile is not asked to supply any."""
    transport, session = _transport(sessions, default_headers=False)
    await _get(transport)
    (call,) = session.calls
    assert b"user-agent" in {k.lower() for k, _ in call["headers"].raw}


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        (CurlECode.COULDNT_CONNECT, "Failed to connect", httpx2.ConnectError),
        (CurlECode.COULDNT_RESOLVE_HOST, "Could not resolve host", httpx2.ConnectError),
        (CurlECode.SSL_CONNECT_ERROR, "TLS connect error", httpx2.ConnectError),
        (CurlECode.UNSUPPORTED_PROTOCOL, "Protocol not supported", httpx2.UnsupportedProtocol),
        (CurlECode.PROXY, "proxy handshake", httpx2.ProxyError),
        (CurlECode.SEND_ERROR, "Send failure", httpx2.WriteError),
        (CurlECode.GOT_NOTHING, "Empty reply from server", httpx2.RemoteProtocolError),
        (CurlECode.BAD_CONTENT_ENCODING, "Unrecognized content encoding", httpx2.DecodingError),
        (CurlECode.OPERATION_TIMEDOUT, "Connection timed out after 1000 milliseconds", httpx2.ConnectTimeout),
        (CurlECode.OPERATION_TIMEDOUT, "Resolving timed out after 1000 milliseconds", httpx2.ConnectTimeout),
        (CurlECode.OPERATION_TIMEDOUT, "Operation too slow. Less than 1 bytes/sec", httpx2.ReadTimeout),
        (CurlECode.GOT_NOTHING.value + 1000, "a code curl_cffi does not know", httpx2.TransportError),
        (0, "no code at all", httpx2.TransportError),
    ],
)
async def test_a_curl_error_becomes_the_httpx_error_a_native_transport_raises(
    sessions: list[_Session], code: CurlECode, message: str, expected: type[httpx2.RequestError]
) -> None:
    """Map a failure to send onto the httpx2 exception class the policy layers classify, keeping curl's message."""
    transport, session = _transport(sessions)
    session.failure = RequestException(message, code)
    with pytest.raises(expected, match=message) as raised:
        await _get(transport)
    assert raised.type is expected


def test_by_default_the_profile_adds_no_headers_and_ten_connections_are_pooled(sessions: list[_Session]) -> None:
    """Build the session without the profile's default headers and with ten pooled connections unless told otherwise."""
    AsyncCurlTransport(impersonate="chrome")
    session = sessions[-1]
    assert (session.init["default_headers"], session.init["max_clients"]) == (False, 10)


async def test_the_curl_response_and_its_infos_ride_the_extensions_and_the_reason_is_kept_as_ascii(
    sessions: list[_Session],
) -> None:
    """Expose curl's response and timing infos, and keep a reason phrase's ASCII, dropping what is not."""
    transport, session = _transport(sessions)
    curl = _CurlResponse()
    curl.reason = "OK ✓"
    curl.infos = {"total_time": 0.5}
    session.respond = lambda: curl

    request = httpx2.Request("GET", _URL)
    response = await transport.handle_async_request(request)

    assert response.extensions["curl"] == {"response": curl, "infos": {"total_time": 0.5}}
    assert response.extensions["reason_phrase"] == b"OK "
    assert response.request is request
    await response.aclose()


async def test_a_curl_error_names_the_request_it_failed(sessions: list[_Session]) -> None:
    """Attach the request to the httpx2 error a failure to send, or a failure mid-body, becomes."""
    transport, session = _transport(sessions)
    session.failure = RequestException("Failed to connect", CurlECode.COULDNT_CONNECT)
    request = httpx2.Request("GET", _URL)
    with pytest.raises(httpx2.ConnectError) as refused:
        await transport.handle_async_request(request)
    assert refused.value.request is request

    session.failure = None
    session.respond = lambda: _CurlResponse(failure=RequestException("Recv failure", CurlECode.RECV_ERROR))
    response = await transport.handle_async_request(request)
    with pytest.raises(httpx2.ReadError) as dropped:
        await response.aread()
    assert dropped.value.request is request


async def test_a_method_curl_cannot_send_is_refused_before_any_request(sessions: list[_Session]) -> None:
    """Refuse a method outside curl_cffi's set without touching the session."""
    transport, session = _transport(sessions)
    async with httpx2.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx2.UnsupportedProtocol):
            await client.request("PROPFIND", _URL)
    assert session.calls == []


async def test_closing_the_transport_closes_the_curl_session(sessions: list[_Session]) -> None:
    """Close the curl session with the transport."""
    transport, session = _transport(sessions)
    await transport.aclose()
    assert session.closed


async def test_closing_the_transport_twice_closes_curl_once() -> None:
    """Return from a second close without touching curl, as when two clients that share the transport each close it."""
    transport = AsyncCurlTransport(impersonate="chrome")
    await transport.aclose()
    await transport.aclose()


async def test_clients_sharing_a_curl_transport_close_its_session_with_the_last(sessions: list[_Session]) -> None:
    """Keep the session open while a client built on the transport is open, and close it with the last of them."""
    transport, session = _transport(sessions)
    first, second = (Client(base_url="https://api.example", http=HttpOptions(transport=transport)) for _ in range(2))

    await first.aclose()
    await first.aclose()  # a client closed twice lets go once
    await first.with_options(deadline=5.0).aclose()  # a view closes nothing
    assert not session.closed
    await second.aclose()
    assert session.closed


async def test_closing_a_shared_curl_transport_itself_closes_its_session(sessions: list[_Session]) -> None:
    """Close the session at the transport's own ``aclose``, though a client built on it is still open."""
    transport, session = _transport(sessions)
    client = Client(base_url="https://api.example", http=HttpOptions(transport=transport))

    await transport.aclose()
    assert session.closed
    await client.aclose()


@pytest.mark.parametrize("closed_by", ["its-last-client", "its-aclose"])
async def test_a_client_cannot_be_built_on_a_closed_curl_transport(sessions: list[_Session], closed_by: str) -> None:
    """Refuse a client on a curl transport that is closed, where it is built: each of its sends would fail.

    They failed with ``Session is closed``, a network failure, retried and charged to the origin's breaker.
    """
    transport, session = _transport(sessions)
    if closed_by == "its-last-client":
        await Client(base_url="https://api.example", http=HttpOptions(transport=transport)).aclose()
    else:
        await transport.aclose()

    with pytest.raises(ValueError, match=r"^this AsyncCurlTransport is closed .*: build a new one for this client$"):
        Client(base_url="https://api.example", http=HttpOptions(transport=transport))
    assert (session.closed, session.calls) == (True, [])


class _Server(ThreadingHTTPServer):
    """A loopback server whose handlers can wait on :attr:`release` and count the POSTs that reached it."""

    release: threading.Event
    posts: int


class _Handler(BaseHTTPRequestHandler):
    """Serve the paths the real-curl tests need, over keep-alive HTTP/1.1.

    ``/gzip`` is a gzip-encoded body; ``/endless`` a body that never ends; ``/redirect`` a 302 to ``/ok``;
    ``/late-head`` waits before an endless body's head; ``/late-body`` and ``/stall`` send the head, then wait
    (``/stall`` after one chunk) until the test is over.
    """

    protocol_version = "HTTP/1.1"
    chunk: ClassVar[bytes] = b"x" * 65536

    def do_POST(self) -> None:
        """Count the POST and drop the connection unanswered the first time, as a server that processed it and died."""
        server = cast("_Server", self.server)
        self.rfile.read(int(self.headers["Content-Length"]))
        server.posts += 1
        if server.posts == 1:
            self.close_connection = True
            return
        self.send_response(_CREATED)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        """Answer the paths."""
        release = cast("_Server", self.server).release
        if self.path == "/late-head":
            release.wait(_LATE)
        self.send_response(httpx2.codes.FOUND if self.path == "/redirect" else httpx2.codes.OK)
        if self.path in {"/ok", "/redirect"}:
            if self.path == "/redirect":
                self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/gzip":
            body = gzip.compress(_PLAIN)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            if self.path in {"/late-body", "/stall"}:
                if self.path == "/stall":
                    self.wfile.write(self.chunk)
                self.wfile.flush()
                release.wait()
                return
            while True:
                self.wfile.write(self.chunk)
        except OSError:  # the client aborted, which is what the test wants
            return


@pytest.fixture
def httpd() -> Iterator[_Server]:
    """Run :class:`_Handler` on a loopback port."""
    httpd = _Server(("127.0.0.1", 0), _Handler)
    httpd.release = threading.Event()
    httpd.posts = 0
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.release.set()
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def server(httpd: _Server) -> str:
    """Return the base URL of the loopback server."""
    return f"http://127.0.0.1:{httpd.server_port}"


class TestRealCurl:
    """Drive real curl against a local server."""

    async def test_curl_decodes_the_body_and_the_response_says_so(self, server: str) -> None:
        """Deliver the decoded body once, without the encoding headers that no longer describe it."""
        transport = AsyncCurlTransport(impersonate="chrome")
        async with httpx2.AsyncClient(transport=transport) as client:
            response = await client.get(f"{server}/gzip")
        assert response.content == _PLAIN
        assert "content-encoding" not in response.headers

    async def test_closing_a_response_early_aborts_an_endless_transfer(self, server: str) -> None:
        """Return from close promptly on a body that never ends, instead of waiting for all of it."""
        transport = AsyncCurlTransport(impersonate="chrome")
        async with httpx2.AsyncClient(transport=transport) as client, client.stream("GET", f"{server}/endless") as r:
            async with asyncio.timeout(_CLOSE_DEADLINE):
                async for _ in r.aiter_raw():
                    break
                await r.aclose()
        assert r.is_closed

    @pytest.mark.parametrize(
        ("headers", "methods", "posts"),
        [
            pytest.param({}, None, 1, id="an-unkeyed-post-is-sent-once"),
            pytest.param({"Idempotency-Key": " "}, None, 1, id="a-blank-keyed-post-is-sent-once"),
            pytest.param({"Idempotency-Key": "k"}, None, 2, id="a-keyed-post-may-be-sent-again"),
            pytest.param({}, frozenset({"POST"}), 2, id="a-post-the-policy-calls-idempotent-may-be-sent-again"),
        ],
    )
    async def test_libcurl_sends_again_only_what_the_retry_layer_would(
        self, httpd: _Server, server: str, headers: dict[str, str], methods: frozenset[str] | None, posts: int
    ) -> None:
        """Send a request the retry layer would not repeat on a fresh connection, so libcurl cannot re-send it itself.

        On a reused keep-alive connection, libcurl answers a connection that died without a response by sending the
        request again on a new one, below the retry layer's write-safety rule.
        """
        transport = AsyncCurlTransport(impersonate="chrome")
        async with httpx2.AsyncClient(transport=transport) as client:
            await client.get(f"{server}/ok")
            request = client.build_request("POST", f"{server}/ok", content=b"order", headers=headers)
            if methods is not None:
                CallContext.of(request).put(RETRY_POLICY, RetryPolicy(methods=methods))
            if posts == 1:
                with pytest.raises(httpx2.TransportError):
                    await client.send(request)
            else:
                assert (await client.send(request)).status_code == _CREATED
        assert httpd.posts == posts

    async def test_a_call_cancelled_while_waiting_for_a_handle_leaves_the_pool_whole(self, server: str) -> None:
        """Give up a call still waiting for a free handle without taking one, so the next call gets the freed handle."""
        transport = AsyncCurlTransport(impersonate="chrome", max_connections=1)
        async with httpx2.AsyncClient(transport=transport) as client:
            async with client.stream("GET", f"{server}/endless"):
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.2):
                        await client.get(f"{server}/ok")
            async with asyncio.timeout(_CLOSE_DEADLINE):
                response = await client.get(f"{server}/ok")
        assert response.status_code == httpx2.codes.OK

    async def test_a_call_cancelled_before_its_head_gives_its_handle_back(self, server: str) -> None:
        """End the transfer of a call cancelled before its head, so it holds no handle and downloads nothing."""
        transport = AsyncCurlTransport(impersonate="chrome", max_connections=1)
        async with httpx2.AsyncClient(transport=transport) as client:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2):
                    await client.get(f"{server}/late-head")
            async with asyncio.timeout(_CLOSE_DEADLINE):
                response = await client.get(f"{server}/ok")
        assert response.status_code == httpx2.codes.OK

    async def test_a_stream_opens_at_its_head_before_any_body_byte(self, server: str) -> None:
        """Return the response at its head, as a native transport does, for a stream whose first event is slow."""
        transport = AsyncCurlTransport(impersonate="chrome")
        async with (
            httpx2.AsyncClient(transport=transport) as client,
            asyncio.timeout(_LATE / 2),
            client.stream("GET", f"{server}/late-body") as response,
        ):
            assert response.status_code == httpx2.codes.OK

    async def test_closing_a_stalled_body_returns_at_once(self, server: str) -> None:
        """Abort a transfer whose body has stalled on close, instead of waiting for curl's own timeout."""
        transport = AsyncCurlTransport(impersonate="chrome")
        async with httpx2.AsyncClient(transport=transport) as client, client.stream("GET", f"{server}/stall") as r:
            async with asyncio.timeout(_LATE / 2):
                async for _ in r.aiter_raw():
                    break
                await r.aclose()
        assert r.is_closed

    async def test_a_redirect_comes_back_to_the_stack_unfollowed(self, server: str) -> None:
        """Return a redirect as it came, so headgate's own redirect handling and the credential guard see the hop."""
        transport = AsyncCurlTransport(impersonate="chrome")
        async with httpx2.AsyncClient(transport=transport) as client:
            response = await client.get(f"{server}/redirect")
        assert (response.status_code, response.headers["location"]) == (httpx2.codes.FOUND, "/ok")


@pytest.mark.parametrize(
    "headers",
    [{"X-Stamp": "a\r\nX-Injected: yes"}, {"X-Stamp": "a\x00b"}],
    ids=["line-break", "nul"],
)
async def test_a_header_no_request_can_send_is_refused_before_curl_sees_it(headers: dict[str, str]) -> None:
    """Refuse a header whose value a hook set with a line break or a NUL, which curl would write as given.

    The options refuse one where it is given; a value set on the way (a minted token, a middleware's stamp) is refused
    here, as httpx2's own transport refuses it, naming the header but not the value.
    """
    transport = AsyncCurlTransport(impersonate="chrome")
    try:
        with pytest.raises(httpx2.LocalProtocolError, match=r"^the header 'X-Stamp' holds a line break or a NUL"):
            await transport.handle_async_request(httpx2.Request("GET", "https://api.example.test/", headers=headers))
    finally:
        await transport.aclose()


@pytest.mark.parametrize("length", ["5", "20"], ids=["short", "long"])
async def test_a_body_its_content_length_misstates_is_refused_before_curl_sends_it(length: str) -> None:
    """Refuse a request whose ``Content-Length`` is not its body's length, as httpx2's own transport refuses it.

    curl sends the header as given and the whole body after it, so a server that reads the declared length takes the
    rest as the start of the next request on the connection.
    """
    transport = AsyncCurlTransport(impersonate="chrome")
    request = httpx2.Request(
        "POST", "https://api.example.test/", headers={"Content-Length": length}, content=b"asset=XBT"
    )
    try:
        with pytest.raises(
            httpx2.LocalProtocolError, match=rf"^Content-Length {length} is not the body's length, 9 bytes"
        ):
            await transport.handle_async_request(request)
    finally:
        await transport.aclose()


async def test_a_head_with_a_body_is_refused_before_curl_drops_it() -> None:
    """Refuse a HEAD that carries a body (a signer's nonce in every body): curl sends none, under the body's length."""
    transport = AsyncCurlTransport(impersonate="chrome")
    request = httpx2.Request("HEAD", "https://api.example.test/", content=b"nonce=1&")
    try:
        with pytest.raises(httpx2.LocalProtocolError, match=r"^curl sends no body with a HEAD request \(8 bytes\)"):
            await transport.handle_async_request(request)
    finally:
        await transport.aclose()


@pytest.mark.parametrize("lengths", [["09"], [str(len(b"asset=XBT"))] * 2], ids=["leading-zero", "repeated"])
async def test_a_content_length_that_reads_as_the_bodys_length_is_sent_over_curl(lengths: list[str]) -> None:
    """Send a ``Content-Length`` spelled with a leading zero, or given twice, which states the body's length."""
    async with serving() as server:
        transport = AsyncCurlTransport(impersonate="chrome")
        headers = [("Content-Length", length) for length in lengths]
        async with httpx2.AsyncClient(transport=transport) as client:
            response = await client.post(server.url("/x"), headers=headers, content=b"asset=XBT")
    assert (response.status_code, [seen.body for seen in server.requests]) == (httpx2.codes.OK, [b"asset=XBT"])


async def test_curl_sends_a_header_value_outside_ascii_as_its_utf_8_bytes() -> None:
    """Send UTF-8 bytes as given (an event stream's ``Last-Event-ID``, a value given as bytes), as httpx2's own does.

    curl_cffi decoded the header lines in the encoding it guessed from its own default headers, ASCII, and raised
    ``UnicodeDecodeError`` before sending anything.
    """
    value = "\u65e5\u672c-\u00e9t\u00e9-42".encode()
    async with serving() as server:
        transport = AsyncCurlTransport(impersonate="chrome")
        async with httpx2.AsyncClient(transport=transport) as client:
            response = await client.get(server.url("/x"), headers=httpx2.Headers([(b"Last-Event-ID", value)]))
    [seen] = server.requests
    assert (response.status_code, seen.headers["last-event-id"].encode("latin-1")) == (httpx2.codes.OK, value)


async def test_curl_refuses_a_header_value_it_cannot_send_as_given() -> None:
    """Refuse bytes that are not UTF-8, which curl_cffi would send re-encoded, naming the header, before sending."""
    transport = AsyncCurlTransport(impersonate="chrome")
    latin_1 = httpx2.Headers([(b"X-Name", "\u00e9t\u00e9".encode("latin-1"))])
    request = httpx2.Request("GET", "https://api.example.test/", headers=latin_1)
    try:
        with pytest.raises(httpx2.LocalProtocolError, match=r"^the header 'X-Name' holds bytes that are not UTF-8"):
            await transport.handle_async_request(request)
    finally:
        await transport.aclose()


async def test_curl_refuses_a_header_name_outside_ascii() -> None:
    """Refuse a header name holding a byte outside ASCII, which no header name holds, before curl_cffi decodes it."""
    transport = AsyncCurlTransport(impersonate="chrome")
    named = httpx2.Headers([("X-Näme".encode(), b"1")])
    request = httpx2.Request("GET", "https://api.example.test/", headers=named)
    try:
        with pytest.raises(httpx2.LocalProtocolError, match=r"^the header name 'X-N.*' holds a byte outside ASCII"):
            await transport.handle_async_request(request)
    finally:
        await transport.aclose()
