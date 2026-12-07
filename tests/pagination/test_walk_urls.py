# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The walk, not the pager, resolves a next-page URL and refuses an https-to-http step, for every pager.

A custom pager returns ``PageRequest(httpx2.URL(target))`` for a URL it read off the wire, as the docs say. The walk
resolves it against the URL that answered (after any redirect), so a relative one does not resolve against
``base_url``, and refuses a next page that would take an ``https`` walk down to plain ``http``, or that is no ``http``
or ``https`` URL with a host, before it is sent. A next URL keeps its own query, with the request's params merged into
it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import httpx2
import pytest

from headgate import BearerAuth, Client, ClientError, HttpOptions, Reader
from headgate.errors import ForbiddenDestinationError
from headgate.pagination import LinkHeader, NextUrl, PageRequest
from headgate.testing import FakeTransport

if TYPE_CHECKING:
    from headgate.pagination import Pager

type _Page = dict[str, list[int]]

_INTS: Reader[_Page] = Reader(lambda response: response.json(), name="ints")


@dataclass(frozen=True)
class _HeaderUrl:
    """A pager whose next URL is the ``X-Next-Url`` header, absolute or relative, forwarded as the docs say."""

    read: Reader[_Page] = _INTS

    def first(self, request: PageRequest) -> PageRequest:
        return request

    def page_items(self, page: _Page) -> list[int]:
        return page["items"]

    def next_page(self, page: _Page, request: PageRequest, response: httpx2.Response) -> PageRequest | None:
        del page, request
        target = response.headers.get("X-Next-Url")
        return None if target is None else PageRequest(httpx2.URL(target))


@dataclass(frozen=True)
class _BodyStr:
    """A pager forwarding the body's ``next`` as the ``str`` it read from JSON, not as an ``httpx2.URL``."""

    read: Reader[_Page] = _INTS

    def first(self, request: PageRequest) -> PageRequest:
        return request

    def page_items(self, page: _Page) -> list[int]:
        return page["items"]

    def next_page(self, page: _Page, request: PageRequest, response: httpx2.Response) -> PageRequest | None:
        del request, response
        following: Any = page.get("next")
        return None if following is None else PageRequest(following)


@dataclass(frozen=True)
class _FilteredNext:
    """A pager following the body's ``next`` URL with the caller's params on every page, less the cursor's name."""

    read: Reader[_Page] = _INTS

    def first(self, request: PageRequest) -> PageRequest:
        return request

    def page_items(self, page: _Page) -> list[int]:
        return page["items"]

    def next_page(self, page: _Page, request: PageRequest, response: httpx2.Response) -> PageRequest | None:
        del response
        following: Any = page.get("next")
        filters = {name: value for name, value in (request.params or {}).items() if name != "cursor"}
        return None if following is None else PageRequest(httpx2.URL(following), filters)


def _items(page: _Page) -> list[int]:
    """Return the items on *page*."""
    return page["items"]


def _next(page: _Page) -> str | None:
    """Return the next URL *page*'s body names, or ``None``."""
    following: object = page.get("next")
    return following if isinstance(following, str) else None


def _client(answers: dict[str, httpx2.Response], sent: list[httpx2.Request]) -> Client:
    """Return a client on ``https://api.example`` answering each path from *answers*, recording what it sends."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return answers[request.url.path]

    return Client(
        base_url="https://api.example/v1",
        auth=BearerAuth("tok"),
        http=HttpOptions(transport=httpx2.MockTransport(handle)),
    )


async def test_a_custom_pager_cannot_downgrade_the_walk() -> None:
    """Refuse a custom pager's next page on plain ``http``, sending nothing to it."""
    sent: list[httpx2.Request] = []
    answers = {
        "/v1/things": httpx2.Response(
            200, json={"items": [1]}, headers={"X-Next-Url": "http://api.example/things2?cursor=secret"}
        ),
        "/things2": httpx2.Response(200, json={"items": [2]}),
    }
    async with _client(answers, sent) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"from https to http://api\.example/things2"):
            await client.paginate("things", pager=_HeaderUrl()).collect()

    assert [str(request.url) for request in sent] == ["https://api.example/v1/things"]


async def test_a_custom_pager_relative_url_resolves_against_the_answering_url() -> None:
    """Resolve a relative next URL against the URL that answered the page, after its redirect, not ``base_url``."""
    sent: list[httpx2.Request] = []
    answers = {
        "/v1/things": httpx2.Response(302, headers={"Location": "https://api.example/v2/things"}),
        "/v2/things": httpx2.Response(200, json={"items": [1]}, headers={"X-Next-Url": "page2"}),
        "/v2/page2": httpx2.Response(200, json={"items": [2]}),
    }
    async with _client(answers, sent) as client:
        items = await client.paginate("things", pager=_HeaderUrl()).collect()

    assert items == [1, 2]
    assert str(sent[-1].url) == "https://api.example/v2/page2"


async def test_a_str_next_url_cannot_downgrade_the_walk() -> None:
    """Refuse an absolute ``http`` next URL a pager forwards as a ``str``, as it refuses an ``httpx2.URL``."""
    sent: list[httpx2.Request] = []
    answers = {
        "/v1/things": httpx2.Response(200, json={"items": [1], "next": "http://api.example/v1/things2?cursor=secret"}),
        "/v1/things2": httpx2.Response(200, json={"items": [2]}),
    }
    async with _client(answers, sent) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"from https to http://api\.example/v1/things2"):
            await client.paginate("things", pager=_BodyStr()).collect()

    assert [str(request.url) for request in sent] == ["https://api.example/v1/things"]


#: Next URLs a walk cannot fetch, and how the refusal names each: a scheme with no host, or one not http or https.
_UNFETCHABLE: Final = [
    ("file:///etc/passwd", "'file:/etc/passwd' has the scheme 'file' and no host"),
    ("mailto:ops@example.com", "'mailto:ops@example.com' has the scheme 'mailto' and no host"),
    ("data:text/plain,hi", "'data:text/plain,hi' has the scheme 'data' and no host"),
    ("javascript:alert(1)", "'javascript:alert(1)' has the scheme 'javascript' and no host"),
    ("urn:isbn:1", "'urn:isbn:1' has the scheme 'urn' and no host"),
    ("ftp://files.example/x", "'ftp://files.example/x' has the scheme 'ftp'"),
]


@pytest.mark.parametrize(
    "pager",
    [_HeaderUrl(), _BodyStr(), NextUrl(_INTS, items=_items, next=_next), LinkHeader(_INTS, items=_items)],
    ids=["own", "own-str", "next-url", "link-header"],
)
@pytest.mark.parametrize(("target", "named"), _UNFETCHABLE, ids=["file", "mailto", "data", "javascript", "urn", "ftp"])
async def test_a_next_url_the_walk_cannot_fetch_is_the_servers_bad_data(
    pager: Pager[int, _Page], target: str, named: str
) -> None:
    """Raise ``ClientError`` for a next URL from the wire that is no http or https URL with a host, sending nothing.

    The URL is the server's bad data, not the caller's mistake, so it is named with the page whose response named it.
    One a pager forwards as a ``str`` with a scheme and no host raised the call's ``ValueError``, blaming the caller.
    """
    sent: list[httpx2.Request] = []
    answers = {
        "/v1/things": httpx2.Response(
            200,
            json={"items": [1], "next": target},
            headers={"X-Next-Url": target, "Link": f'<{target}>; rel="next"'},
        )
    }
    async with _client(answers, sent) as client:
        with pytest.raises(ClientError) as raised:
            await client.paginate("things", pager=pager).collect()

    assert type(raised.value) is ClientError
    assert str(raised.value) == (
        f"[api.example] invalid next-page URL after page 1: {named}, where a walk fetches only http and https URLs "
        "with a host"
    )
    assert (raised.value.method, raised.value.url) == ("GET", "things")
    assert len(sent) == 1


async def test_an_https_next_url_with_no_host_is_refused_on_an_http_walk() -> None:
    """Refuse ``https:x``, to which httpx2 joins an ``http`` page's URL lending no host, though its scheme is https."""
    page = httpx2.Response(200, json={"items": [1]}, headers={"X-Next-Url": "https:x"})
    fake = FakeTransport().reply("GET", "/v1/things", page)
    async with Client(base_url="http://api.example/v1", http=HttpOptions(transport=fake)) as client:
        with pytest.raises(ClientError) as raised:
            await client.paginate("things", pager=_HeaderUrl()).collect()

    assert str(raised.value) == (
        "[api.example] invalid next-page URL after page 1: 'https:x' has the scheme 'https' and no host, where a walk "
        "fetches only http and https URLs with a host"
    )
    assert len(fake.calls) == 1


async def test_a_str_next_url_with_a_host_and_no_scheme_resolves_against_the_answering_url() -> None:
    """Resolve a ``str`` next URL ``//cdn.example/...`` against the page that named it, as an ``httpx2.URL`` is.

    A call refuses a URL with a host and no scheme as the caller's mistake; from the wire it is a reference to another
    host, which the walk follows over the answering page's scheme, as it does an absolute next URL.
    """
    sent: list[httpx2.Request] = []
    answers = {
        "/v1/things": httpx2.Response(200, json={"items": [1], "next": "//cdn.example/v1/page2"}),
        "/v1/page2": httpx2.Response(200, json={"items": [2]}),
    }
    async with _client(answers, sent) as client:
        items = await client.paginate("things", pager=_BodyStr()).collect()

    assert items == [1, 2]
    assert str(sent[-1].url) == "https://cdn.example/v1/page2"
    assert "authorization" not in sent[-1].headers


async def test_a_str_next_url_that_does_not_parse_names_the_page_that_named_it() -> None:
    """Raise ``ClientError`` for a ``str`` next URL httpx2 cannot parse, naming the request of the page naming it."""
    sent: list[httpx2.Request] = []
    answers = {"/v1/things": httpx2.Response(200, json={"items": [1], "next": "http://[::1"})}
    async with _client(answers, sent) as client:
        with pytest.raises(ClientError, match=r"^\[api\.example\] invalid next-page URL after page 1: ") as raised:
            await client.paginate("things", pager=_BodyStr(), params={"q": "x"}).collect()

    assert type(raised.value) is ClientError
    assert (raised.value.method, raised.value.url) == ("GET", "things?q=x")
    assert len(sent) == 1


async def test_a_relative_str_next_url_still_joins_base_url() -> None:
    """Send a relative ``str`` next URL as a call's own: joined onto ``base_url``, not the answering URL."""
    sent: list[httpx2.Request] = []
    answers = {
        "/v1/things": httpx2.Response(302, headers={"Location": "https://api.example/v2/things"}),
        "/v2/things": httpx2.Response(200, json={"items": [1], "next": "page2"}),
        "/v1/page2": httpx2.Response(200, json={"items": [2]}),
    }
    async with _client(answers, sent) as client:
        items = await client.paginate("things", pager=_BodyStr()).collect()

    assert items == [1, 2]
    assert str(sent[-1].url) == "https://api.example/v1/page2"


async def test_a_next_urls_own_query_is_sent_with_the_requests_params() -> None:
    """Send the cursor a next URL carries with the caller's filters after it, on a walk resumed from a saved cursor."""
    fake = FakeTransport().reply(
        "GET",
        "/v1/items",
        httpx2.Response(200, json={"items": [1], "next": "https://api.example/v1/items?cursor=c2"}),
        httpx2.Response(200, json={"items": [2]}),
    )
    async with Client(base_url="https://api.example/v1", http=HttpOptions(transport=fake)) as client:
        walk = client.paginate("items", pager=_FilteredNext(), params={"cursor": "c1", "status": "open"})
        items = await walk.collect()

    assert items == [1, 2]
    assert [str(call.url) for call in fake.calls] == [
        "https://api.example/v1/items?cursor=c1&status=open",
        "https://api.example/v1/items?cursor=c2&status=open",
    ]
