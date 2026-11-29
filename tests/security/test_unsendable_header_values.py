# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A header value no request can carry fails as headgate's error, and never as one that holds the value.

httpx2 writes a ``str`` header value as ASCII, so a character outside it raised ``UnicodeEncodeError``, outside
headgate's errors, whose ``object`` held the whole value: a token, a key. A token minted so stayed cached, and failed
every call until it was due for refresh. A static value is refused where it is given, naming the header; a minted
token fails its call as an unusable token response, and the next call mints afresh. An event stream's
``Last-Event-ID`` is the one value sent as UTF-8, as the HTML standard sends it.
"""

from __future__ import annotations

import traceback
from typing import TYPE_CHECKING, override

import httpx2
import pytest

from headgate import (
    BearerAuth,
    CachedTokenAuth,
    Client,
    HttpOptions,
    Minted,
    StaticHeaderAuth,
    nothing,
)
from headgate.errors import ResponseParseError
from headgate.testing import FakeTransport

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

#: A credential with a character outside ASCII.
_UNSENDABLE = "s3cret-töken"

_BASE = "https://api.example.test/v1"


class _MintsUnsendable(CachedTokenAuth):
    """A token auth whose token endpoint answers with a token no header can carry, counting its mints."""

    def __init__(self) -> None:
        """Start with no mints."""
        self.mints = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        yield Minted(_UNSENDABLE, 3600.0)


async def test_a_minted_token_no_header_can_carry_fails_the_call_and_is_not_kept() -> None:
    """Raise an unusable-token ``ResponseParseError`` that holds no part of the token; the next call mints afresh."""
    auth = _MintsUnsendable()
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=auth, http=HttpOptions(transport=fake))

    for _ in range(2):
        with pytest.raises(ResponseParseError, match=r"^\[_MintsUnsendable\] unusable token: ") as raised:
            await built.get("x", expect=nothing)
        assert _UNSENDABLE not in "".join(traceback.format_exception(raised.value))

    assert (auth.mints, fake.calls) == (2, ())


@pytest.mark.parametrize(
    "build",
    [
        lambda: BearerAuth(_UNSENDABLE),
        lambda: StaticHeaderAuth({"X-Api-Key": _UNSENDABLE}),
        lambda: HttpOptions(headers={"X-Api-Key": _UNSENDABLE}),
    ],
    ids=["bearer", "static-header", "default-header"],
)
def test_a_header_value_no_request_can_carry_is_refused_where_it_is_given(build: Callable[[], object]) -> None:
    """Refuse it with ``ValueError`` naming the header, and not the value, rather than fail every call with it."""
    with pytest.raises(ValueError, match=r"a character outside ASCII") as raised:
        build()
    assert _UNSENDABLE not in str(raised.value)


async def test_a_calls_header_value_no_request_can_carry_is_refused_before_it_is_sent() -> None:
    """Refuse a call's own header value outside ASCII with ``ValueError`` naming the header, before it is sent."""
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, http=HttpOptions(transport=fake))

    with pytest.raises(ValueError, match=r"a character outside ASCII under 'X-Api-Key'") as raised:
        await built.get("x", headers={"X-Api-Key": _UNSENDABLE}, expect=nothing)
    assert (_UNSENDABLE in str(raised.value), fake.calls) == (False, ())


async def test_an_event_streams_last_event_id_is_sent_as_utf_8() -> None:
    """Send a ``Last-Event-ID`` outside ASCII as UTF-8, as the HTML standard sends it, to resume where it left off."""
    stream = httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"data: x\n\n")
    fake = FakeTransport().reply("GET", "/v1/feed", stream)
    built = Client(base_url=_BASE, http=HttpOptions(transport=fake))

    async with built.events("feed", last_event_id="\u65e5\u672c-42") as events:
        [event] = [event async for event in events.aiter_events()]

    [sent] = fake.calls
    assert (event.data, sent.headers.get_list("Last-Event-ID")) == ("x", ["\u65e5\u672c-42"])
    assert (b"Last-Event-ID", "\u65e5\u672c-42".encode()) in sent.headers.raw
