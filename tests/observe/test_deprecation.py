# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Deprecation (RFC 9745) and Sunset (RFC 8594) headers become one ``DeprecationNoticed`` event per call."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from headgate import as_bytes, nothing
from headgate._deprecation import parse_deprecation, parse_http_date
from headgate.events import DeprecationNoticed
from headgate.testing import FakeTransport, TestClock
from tests.observe._support import client
from tests.support.events import Recorder

#: 2023-06-30T23:59:59Z, RFC 9745's example, as seconds since the epoch and as an HTTP-date.
_EPOCH = 1688169599
_WHEN = datetime(2023, 6, 30, 23, 59, 59, tzinfo=UTC)
_HTTP_DATE = "Fri, 30 Jun 2023 23:59:59 GMT"
_SUNSET = "Sun, 30 Jun 2024 23:59:59 GMT"
_SUNSET_WHEN = datetime(2024, 6, 30, 23, 59, 59, tzinfo=UTC)
_TWO_HOURS = timedelta(hours=2)
#: An HTTP-date on the last day ``datetime`` holds, in a zone west of UTC: past its range once it is read as UTC.
_PAST_RANGE_IN_UTC = "Fri, 31 Dec 9999 23:59:59 -2359"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(f"@{_EPOCH}", (True, _WHEN), id="rfc-9745-date"),
        pytest.param(f" @{_EPOCH} ", (True, _WHEN), id="padded"),
        pytest.param("true", (True, None), id="draft-true"),
        pytest.param("TRUE", (True, None), id="draft-true-any-case"),
        pytest.param(_HTTP_DATE, (True, _WHEN), id="draft-http-date"),
        pytest.param(
            "Fri, 30 Jun 2023 23:59:59 +0200", (True, datetime(2023, 6, 30, 21, 59, 59, tzinfo=UTC)), id="zone"
        ),
        pytest.param("@" + "9" * 15, (False, None), id="past-datetime-range"),
        pytest.param(_PAST_RANGE_IN_UTC, (False, None), id="http-date-past-datetime-range-in-utc"),
        pytest.param("@1.5", (False, None), id="decimal-not-date"),
        pytest.param("soon", (False, None), id="garbage"),
        pytest.param("", (False, None), id="empty"),
    ],
)
def test_both_deprecation_formats_parse(value: str, expected: tuple[bool, datetime | None]) -> None:
    """Read RFC 9745's ``@<epoch>`` and the drafts' ``true`` and HTTP-date; refuse anything else."""
    assert parse_deprecation(value) == expected


def test_a_zoneless_http_date_is_utc() -> None:
    """Read a date without a zone (``-0000``) as UTC."""
    assert parse_http_date("Fri, 30 Jun 2023 23:59:59 -0000") == _WHEN


def _headers_call(headers: dict[str, str]) -> tuple[FakeTransport, Recorder]:
    """Return a fake answering ``GET /v1/old`` with *headers*, and a recorder."""
    return FakeTransport().reply("GET", "/v1/old", httpx2.Response(200, headers=headers)), Recorder()


async def test_a_deprecated_endpoint_reports_its_date_sunset_and_links() -> None:
    """Emit one event with both dates and both links, resolved against the request and sanitized."""
    fake, recorder = _headers_call(
        {
            "Deprecation": f"@{_EPOCH}",
            "Sunset": _SUNSET,
            "Link": '<https://docs.example.test/migrate?sig=abc>; rel="deprecation", </v2/policy>; rel="sunset"',
        }
    )
    await client(fake, recorder).get("old", expect=nothing)

    (event,) = recorder.of(DeprecationNoticed)
    assert event == DeprecationNoticed(
        call=event.call,
        deprecated=True,
        deprecated_at=_WHEN,
        sunset_at=_SUNSET_WHEN,
        link="https://docs.example.test/migrate?sig=***",
        sunset_link="https://api.example.test/v2/policy",
    )
    assert event.call.url == "old"


@pytest.mark.parametrize(
    "links",
    [
        pytest.param(['</d>; rel="deprecation sunset"'], id="one-link-two-relations"),
        pytest.param(["</d>; rel=Deprecation, </d>; rel=SUNSET"], id="any-case"),
        pytest.param(['</d>; title="a, <x>; rel=next"; rel="sunset deprecation"'], id="comma-in-a-quoted-value"),
        pytest.param(['</x>; rel="next"; rel="deprecation"', '</d>; rel="deprecation sunset"'], id="first-rel-wins"),
    ],
)
async def test_link_relations_are_read_as_rfc_8288_writes_them(links: list[str]) -> None:
    """Find each relation among a link's space-separated, case-insensitive ``rel`` values, in every ``Link`` field."""
    headers = httpx2.Headers([("Deprecation", "true"), *(("Link", link) for link in links)])
    fake = FakeTransport().reply("GET", "/v1/old", httpx2.Response(200, headers=headers))
    recorder = Recorder()
    await client(fake, recorder).get("old", expect=nothing)

    (event,) = recorder.of(DeprecationNoticed)
    assert (event.link, event.sunset_link) == ("https://api.example.test/d", "https://api.example.test/d")


@pytest.mark.parametrize(
    ("wall_clock", "deprecated"),
    [(_EPOCH - 1, False), (_EPOCH, True)],
    ids=["date-to-come", "date-come"],
)
@pytest.mark.parametrize("streamed", [False, True], ids=["verb", "stream"])
async def test_a_date_is_deprecated_once_the_clients_wall_clock_reaches_it(
    wall_clock: float, *, deprecated: bool, streamed: bool
) -> None:
    """Report a ``Deprecation`` date the client's wall clock has not reached as the date the deprecation begins.

    RFC 9745 reads a date to come as when the endpoint will be deprecated, but ``deprecated`` was ``True`` for it. The
    event is still sent without a ``Sunset``, so an observer learns of the date before it comes.
    """
    fake = FakeTransport().reply("GET", "/v1/old", httpx2.Response(200, headers={"Deprecation": f"@{_EPOCH}"}))
    recorder = Recorder()
    with TestClock(epoch=wall_clock).install():
        sdk = client(fake, recorder)
    if streamed:
        async with sdk.stream("old"):
            pass
    else:
        await sdk.get("old", expect=nothing)

    (event,) = recorder.of(DeprecationNoticed)
    assert (event.deprecated, event.deprecated_at, event.sunset_at) == (deprecated, _WHEN, None)


async def test_a_sunset_alone_is_reported_without_deprecation() -> None:
    """Report a ``Sunset`` header on its own, not deprecated, with no links."""
    fake, recorder = _headers_call({"Sunset": _SUNSET})
    await client(fake, recorder).get("old", expect=nothing)

    (event,) = recorder.of(DeprecationNoticed)
    assert (event.deprecated, event.deprecated_at, event.sunset_at, event.link) == (False, None, _SUNSET_WHEN, None)


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="neither"),
        pytest.param({"Deprecation": "maybe"}, id="invalid-deprecation"),
        pytest.param({"Sunset": "later"}, id="invalid-sunset"),
        pytest.param({"Deprecation": _PAST_RANGE_IN_UTC}, id="deprecation-past-datetime-range-in-utc"),
        pytest.param({"Sunset": _PAST_RANGE_IN_UTC}, id="sunset-past-datetime-range-in-utc"),
        pytest.param({"Link": '</d>; rel="deprecation"'}, id="link-alone"),
    ],
)
async def test_nothing_valid_announces_nothing(headers: dict[str, str]) -> None:
    """Emit no event without a valid ``Deprecation`` or ``Sunset`` header, and let the call it came on succeed."""
    fake, recorder = _headers_call(headers)
    await client(fake, recorder).get("old", expect=nothing)
    assert recorder.of(DeprecationNoticed) == []


async def test_a_streamed_call_reports_its_deprecation() -> None:
    """Announce from a streamed response's head too."""
    fake = FakeTransport().reply("GET", "/v1/old", httpx2.Response(200, content=b"a", headers={"Deprecation": "true"}))
    recorder = Recorder()
    async with client(fake, recorder).stream("old") as stream:
        chunks = [chunk async for chunk in stream.aiter_bytes()]

    assert chunks == [b"a"]
    (event,) = recorder.of(DeprecationNoticed)
    assert (event.deprecated, event.deprecated_at) == (True, None)


async def test_a_client_without_observers_reads_no_header() -> None:
    """Skip the parse when nobody listens: the call still succeeds."""
    fake, _ = _headers_call({"Deprecation": "true"})
    assert await client(fake).get("old", expect=as_bytes) == b""


@pytest.mark.parametrize(
    ("links", "expected"),
    [
        pytest.param(['<http://[::1>; rel="deprecation"'], None, id="alone"),
        pytest.param(
            ['<http://[::1>; rel="deprecation", </d>; rel="deprecation"'], "https://api.example.test/d", id="then"
        ),
    ],
)
async def test_a_link_that_is_no_url_is_skipped(links: list[str], expected: str | None) -> None:
    """Skip a link the request's URL cannot resolve: the header is advisory, so the call it came on still succeeds."""
    headers = httpx2.Headers([("Deprecation", "true"), *(("Link", link) for link in links)])
    fake = FakeTransport().reply("GET", "/v1/old", httpx2.Response(200, content=b"ok", headers=headers))
    recorder = Recorder()
    assert await client(fake, recorder).get("old", expect=as_bytes) == b"ok"

    (event,) = recorder.of(DeprecationNoticed)
    assert (event.deprecated, event.link) == (True, expected)
