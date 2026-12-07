# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A call's URL is a literal, a t-string or an absolute ``httpx2.URL``: the last is a wire URL, sent as it is.

A relative ``httpx2.URL`` is refused, since it would only skip escaping: ``httpx2.URL(f"items/{uid}")`` resolves
``../admin`` as a dot segment. A URL of any other kind is refused too, rather than sent as its text.
"""

from __future__ import annotations

import re
from typing import Any, LiteralString, cast

import httpx2
import pytest

from headgate import Auth, BearerAuth, CallPolicy, Client, HttpOptions, Rate, nothing
from headgate.events import CallFinished
from tests.support.events import Recorder

_BASE = "https://api.test/"


def _client(sent: list[httpx2.Request], recorder: Recorder, *, auth: Auth | None = None) -> Client:
    """Return a client on ``_BASE`` that records each request in *sent*."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(httpx2.codes.OK, request=request)

    return Client(
        base_url=_BASE,
        auth=auth,
        policy=CallPolicy(rate=Rate.per_second(1000), retry=None),
        http=HttpOptions(transport=httpx2.MockTransport(handle)),
        observers=(recorder,),
    )


async def test_a_url_object_is_sent_verbatim() -> None:
    """Send an ``httpx2.URL`` as it is, escapes and query included, and report no route for it."""
    sent: list[httpx2.Request] = []
    recorder = Recorder()
    async with _client(sent, recorder) as client:
        await client.get(httpx2.URL("https://api.test/items/a%2Fb?x=1"), expect=nothing)

    assert sent[0].url.raw_path == b"/items/a%2Fb?x=1"
    (finished,) = recorder.of(CallFinished)
    assert finished.call.template is None


async def test_a_url_objects_own_query_is_kept_beside_params() -> None:
    """Merge ``params=`` into an ``httpx2.URL``'s own query, and name the merged query, its secrets redacted."""
    sent: list[httpx2.Request] = []
    recorder = Recorder()
    async with _client(sent, recorder) as client:
        url = httpx2.URL("https://api.test/items?cursor=abc&token=t0k")
        await client.get(url, expect=nothing, params={"q": "z", "api_key": "s3cret"})

    assert str(sent[0].url) == "https://api.test/items?cursor=abc&token=t0k&q=z&api_key=s3cret"
    (finished,) = recorder.of(CallFinished)
    assert finished.call.full_url == "https://api.test/items?cursor=abc&token=***&q=z&api_key=***"


async def test_an_absolute_url_object_is_sent_as_given() -> None:
    """Send an absolute ``httpx2.URL`` to its own origin, withholding the client's credential there."""
    sent: list[httpx2.Request] = []
    async with _client(sent, Recorder(), auth=BearerAuth("secret")) as client:
        await client.get(httpx2.URL("https://other.test/v2/x"), expect=nothing)
        await client.get("x", expect=nothing)

    foreign, home = sent
    assert str(foreign.url) == "https://other.test/v2/x"
    assert "Authorization" not in foreign.headers
    assert home.headers["Authorization"] == "Bearer secret"


async def test_a_t_string_is_still_escaped() -> None:
    """Escape a t-string's interpolation as one path segment."""
    sent: list[httpx2.Request] = []
    async with _client(sent, Recorder()) as client:
        await client.get(t"items/{'a/b'}", expect=nothing)

    assert sent[0].url.raw_path == b"/items/a%2Fb"


async def test_a_relative_url_object_is_refused() -> None:
    """Refuse a relative ``httpx2.URL`` before anything is sent, pointing to the t-string that escapes."""
    sent: list[httpx2.Request] = []
    async with _client(sent, Recorder(), auth=BearerAuth("secret")) as client:
        with pytest.raises(TypeError, match=r"a relative httpx2\.URL skips escaping: write a t-string") as raised:
            await client.get(httpx2.URL("items/../admin"), expect=nothing)

    assert "'items/../admin'" in str(raised.value)
    assert sent == []


@pytest.mark.parametrize("url", [None, b"items", ["items"], 3], ids=["none", "bytes", "list", "int"])
async def test_a_url_of_another_kind_is_refused(url: object) -> None:
    """Refuse a URL that is no ``str``, t-string or ``httpx2.URL``, rather than send its text with the credentials."""
    sent: list[httpx2.Request] = []
    async with _client(sent, Recorder(), auth=BearerAuth("secret")) as client:
        with pytest.raises(TypeError, match=r"^url= takes a literal str, a t-string or an absolute httpx2\.URL"):
            await client.get(cast("Any", url), expect=nothing)

    assert sent == []


#: What a call URL that is neither a path nor an absolute URL is refused with, up to what it has.
_NOT_JOINABLE = r"^url= takes a path, joined onto base_url, or an absolute http or https URL \(got "


@pytest.mark.parametrize(
    ("url", "has"),
    [
        ("mailto:ops@api.test", "the scheme 'mailto' and no host"),
        ("localhost:8080/items", "the scheme 'localhost' and no host"),
        ("ops:cancel", "the scheme 'ops' and no host"),
        ("https:///items", "the scheme 'https' and no host"),
    ],
    ids=["mailto", "host-as-scheme", "colon-in-first-segment", "https-without-host"],
)
async def test_a_url_with_a_scheme_and_no_host_is_refused(url: str, has: str) -> None:
    """Refuse a URL with a scheme and no host, unsent: httpx2 joined it onto ``base_url``, less its scheme.

    ``mailto:ops@api.test`` was sent to ``https://api.test/ops@api.test``, and ``ops:cancel`` to ``.../cancel``.
    """
    sent: list[httpx2.Request] = []
    async with _client(sent, Recorder()) as client:
        with pytest.raises(
            ValueError, match=rf"{_NOT_JOINABLE}{re.escape(repr(url))}, which has {has}\): give an "
        ) as raised:
            await client.get(cast("LiteralString", url), expect=nothing)

    assert "write a path whose first segment holds a ':' after './', as './ops:cancel'" in str(raised.value)
    assert sent == []


@pytest.mark.parametrize(
    "url",
    ["ftp://files.api.test/report.csv", httpx2.URL("ftp://files.api.test/report.csv"), "wss://api.test/feed"],
    ids=["str", "url-object", "websocket"],
)
async def test_a_url_with_a_host_and_a_scheme_other_than_http_is_refused(url: object) -> None:
    """Refuse an absolute URL whose scheme is neither http nor https, unsent, as a walk refuses such a next URL.

    It reached the network transport, which failed it as a ``TransportError``: httpx2 sends only http and https.
    """
    sent: list[httpx2.Request] = []
    scheme = str(url).partition(":")[0]
    message = (
        f"url= takes a path, joined onto base_url, or an absolute http or https URL (got {str(url)!r}, which has the "
        f"scheme {scheme!r}): headgate speaks HTTP"
    )
    async with _client(sent, Recorder()) as client:
        with pytest.raises(ValueError, match=rf"^{re.escape(message)}$"):
            await client.get(cast("Any", url), expect=nothing)

    assert sent == []


@pytest.mark.parametrize("operation", ["123", "abc", "job-1", "x1"])
async def test_a_value_never_makes_a_t_strings_scheme(operation: str) -> None:
    """Join a t-string whose ``:`` follows a value as a path, whatever the value holds, as ``./`` would.

    ``t"{oid}:cancel"`` was sent for ``"123"``, which no scheme starts with, and refused for ``"abc"`` as the scheme
    ``abc`` with no host: whether the call was sent hung on the value.
    """
    sent: list[httpx2.Request] = []
    async with _client(sent, Recorder()) as client:
        await client.post(t"{operation}:cancel", expect=nothing)
        await client.post(t"./{operation}:cancel", expect=nothing)
        await client.post(t"{t'{operation}'}:cancel", expect=nothing)
        await client.post(t"{operation:raw}:cancel", expect=nothing)

    assert [request.url.raw_path for request in sent] == [f"/{operation}:cancel".encode()] * 4


async def test_a_t_strings_literal_text_makes_its_scheme() -> None:
    """Judge a t-string's scheme by its literal text: refuse one with a scheme and no host, send an absolute one."""
    sent: list[httpx2.Request] = []
    batch, host = "batch", "other.test"
    prefix = t"https://{host}"
    async with _client(sent, Recorder()) as client:
        with pytest.raises(ValueError, match=rf"{_NOT_JOINABLE}'items:batch', which has the scheme 'items' and no "):
            await client.get(t"items:{batch}", expect=nothing)
        with pytest.raises(ValueError, match=rf"{_NOT_JOINABLE}'ftp://other.test/x', which has the scheme 'ftp'\)"):
            await client.get(t"ftp://{host}/x", expect=nothing)
        await client.get(t"https://{host}/x", expect=nothing)
        await client.get(t"{prefix}/y", expect=nothing)

    assert [str(request.url) for request in sent] == ["https://other.test/x", "https://other.test/y"]


@pytest.mark.parametrize("url", ["//evil.test/x", "///x"])
async def test_a_url_with_a_host_and_no_scheme_is_refused(url: str) -> None:
    """Refuse a URL with a host and no scheme: httpx2 joined ``//evil.test/x`` onto ``base_url``, its host dropped."""
    sent: list[httpx2.Request] = []
    path = url.removeprefix("/")
    async with _client(sent, Recorder()) as client:
        with pytest.raises(
            ValueError,
            match=rf"{_NOT_JOINABLE}{re.escape(repr(url))}, which has a host and no scheme\): give an absolute URL its "
            r"scheme, as 'https://api\.example/items', and start a path with one '/'$",
        ):
            await client.get(cast("LiteralString", url), expect=nothing)
        with pytest.raises(ValueError, match=rf"{_NOT_JOINABLE}{re.escape(repr(url))}, which has a host and no "):
            await client.get(t"/{path:raw}", expect=nothing)

    assert sent == []


@pytest.mark.parametrize("url", ["items/a:b", "./a:b", "https://api.test/a:b", "1a:b"])
async def test_a_path_or_an_absolute_url_holding_a_colon_is_sent(url: str) -> None:
    """Send a path whose ``:`` is past its first segment, or follows ``./`` or a digit, and an absolute URL."""
    sent: list[httpx2.Request] = []
    async with _client(sent, Recorder()) as client:
        await client.get(cast("LiteralString", url), expect=nothing)

    assert sent[0].url.raw_path.endswith(b"a:b")
