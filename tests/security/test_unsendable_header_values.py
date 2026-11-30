# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A header value no request can carry fails as headgate's error, and never as one that holds the value.

httpx2 writes a ``str`` header value as ASCII, so a character outside it raised ``UnicodeEncodeError``, outside
headgate's errors, whose ``object`` held the whole value: a token, a key. A token minted so stayed cached, and failed
every call until it was due for refresh. A static value is refused where it is given, naming the header; a minted
token fails its call as an unusable token response, the calls waiting on its mint share that failure, and the next
call mints afresh, whether the default ``attach`` or an override wrote it. A value given as bytes is sent as given. An
event stream's ``Last-Event-ID`` is the one ``str`` value sent as UTF-8, as the HTML standard sends it.
"""

from __future__ import annotations

import asyncio
import re
import traceback
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import (
    BearerAuth,
    CachedTokenAuth,
    CallPolicy,
    Client,
    HttpOptions,
    IdempotencyKeys,
    Json,
    Minted,
    SigningAuth,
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
        # A mint takes a round trip: the calls behind this one wait on its lock meanwhile.
        await asyncio.sleep(0)
        yield Minted(_UNSENDABLE, 3600.0)


class _AttachesUnsendable(_MintsUnsendable):
    """The same, its token attached in a header of its own by an ``attach`` override."""

    credential_headers: ClassVar = frozenset({"x-token"})

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        request.headers["X-Token"] = token


def _holds(error: BaseException | None, secret: str) -> bool:
    """Return whether *error*, or one chained to it, holds *secret*: in its traceback, its notes or its ``object``."""
    while error is not None:
        if secret in "".join(traceback.format_exception(error)) or secret in str(getattr(error, "object", "")):
            return True
        error = error.__cause__ or error.__context__
    return False


@pytest.mark.parametrize("auth", [_MintsUnsendable, _AttachesUnsendable], ids=["default-attach", "attach-override"])
async def test_a_minted_token_no_header_can_carry_fails_the_call_and_is_not_kept(auth: type[_MintsUnsendable]) -> None:
    """Raise an unusable-token ``ResponseParseError`` that holds no part of the token; the next call mints afresh."""
    minting = auth()
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=minting, http=HttpOptions(transport=fake))

    for _ in range(2):
        with pytest.raises(ResponseParseError, match=rf"^\[{auth.__name__}\] unusable token: ") as raised:
            await built.get("x", expect=nothing)
        assert not _holds(raised.value, _UNSENDABLE)

    assert (minting.mints, fake.calls) == (2, ())


@pytest.mark.parametrize("auth", [_MintsUnsendable, _AttachesUnsendable], ids=["default-attach", "attach-override"])
async def test_calls_waiting_on_a_mint_share_its_unusable_tokens_failure(auth: type[_MintsUnsendable]) -> None:
    """Fail every call that waited on the mint with its error, rather than mint once more for each of them.

    The token was dropped after the mint lock was released, with no failure recorded for the calls waiting on it, so
    each found no token and minted again in turn.
    """
    minting = auth()
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=minting, http=HttpOptions(transport=fake))

    results = await asyncio.gather(*(built.get("x", expect=nothing) for _ in range(5)), return_exceptions=True)

    assert [type(result) for result in results] == [ResponseParseError] * 5
    assert (minting.mints, fake.calls) == (1, ())


class _SignsUnsendable(SigningAuth):
    """A signer whose signature holds a character outside ASCII."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["X-Signature"] = _UNSENDABLE


async def test_a_signature_no_header_can_carry_fails_the_call_without_it() -> None:
    """Raise ``ValueError`` naming the ``sign`` that wrote it, holding no part of the value, before it is sent."""
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=_SignsUnsendable(), http=HttpOptions(transport=fake))

    with pytest.raises(ValueError, match=r"^_SignsUnsendable\.sign wrote a value no header can carry") as raised:
        await built.get("x", expect=nothing)
    assert (_holds(raised.value, _UNSENDABLE), fake.calls) == (False, ())


async def test_an_idempotency_key_no_header_can_carry_is_refused_before_it_is_sent() -> None:
    """Refuse a key from ``IdempotencyKeys(factory=)`` outside ASCII with ``ValueError`` naming the factory.

    The factory's first key, which ``IdempotencyKeys`` makes to check it where it is built, is sound; the call's is not.
    """
    fake = FakeTransport().reply("POST", "/v1/x", 200)
    keys = iter(["checked", "cl\u00e9-1"])
    policy = CallPolicy(idempotency=IdempotencyKeys(factory=lambda: next(keys)))
    built = Client(base_url=_BASE, policy=policy, http=HttpOptions(transport=fake))

    with pytest.raises(ValueError, match=r"^IdempotencyKeys\(factory=\.\.\.\) takes header values in ASCII"):
        await built.post("x", body=Json({}), expect=nothing)
    assert fake.calls == ()


@pytest.mark.parametrize(
    ("build", "option"),
    [
        (lambda: BearerAuth(_UNSENDABLE), "BearerAuth(token=)"),
        (lambda: StaticHeaderAuth({"X-Api-Key": _UNSENDABLE}), "headers="),
        (lambda: HttpOptions(headers={"X-Api-Key": _UNSENDABLE}), "headers="),
        (lambda: HttpOptions(user_agent=f"{_UNSENDABLE}/1.0"), "user_agent="),
    ],
    ids=["bearer", "static-header", "default-header", "user-agent"],
)
def test_a_header_value_no_request_can_carry_is_refused_where_it_is_given(
    build: Callable[[], object], option: str
) -> None:
    """Refuse it with ``ValueError`` naming the option, and not the value, rather than fail every call with it."""
    with pytest.raises(ValueError, match=rf"^{re.escape(option)} takes header values in ASCII") as raised:
        build()
    assert _UNSENDABLE not in str(raised.value)


async def test_a_calls_header_value_given_as_bytes_is_sent_as_given() -> None:
    """Send the bytes of a call's ``httpx2.Headers`` value as given, as httpx2 writes them, though not ASCII."""
    value = "\u65e5\u672c.txt".encode()
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, http=HttpOptions(transport=fake))

    await built.get("x", headers=httpx2.Headers([(b"X-Filename", value)]), expect=nothing)

    [sent] = fake.calls
    assert (b"X-Filename", value) in sent.headers.raw


def test_a_default_header_value_given_as_bytes_outside_ascii_is_refused() -> None:
    """Refuse it where it is given, since default headers are kept as text, pointing at a call's own ``headers=``."""
    headers = httpx2.Headers([(b"X-Filename", "\u65e5\u672c.txt".encode())])
    with pytest.raises(ValueError, match=r"^headers= takes header values in ASCII, which it keeps as text"):
        HttpOptions(headers=headers)


def test_a_header_value_given_as_bytes_is_refused_for_a_line_break() -> None:
    """Refuse bytes holding a line break, which would end the header there, as for a ``str`` value."""
    with pytest.raises(ValueError, match=r"^headers= takes header values with no CR, LF or NUL \(got one under"):
        HttpOptions(headers=httpx2.Headers([(b"X-Key", b"a\r\nX-Evil: 1")]))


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


class _AttachesUndeclared(CachedTokenAuth):
    """A token auth whose ``attach`` sets a header it does not declare (a typo), counting its mints."""

    credential_headers: ClassVar = frozenset({"x-token"})

    def __init__(self) -> None:
        """Start with no mints."""
        self.mints = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        await asyncio.sleep(0)
        yield Minted("token", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        request.headers["X-Undeclared"] = token


async def test_an_attach_error_of_its_own_keeps_the_token_it_was_handed() -> None:
    """Fail every call on the ``attach`` that sets an undeclared header, minting once, as it did before.

    The fresh token's first ``attach`` runs under the mint lock, before it is cached; one that raised ``TypeError``
    cached nothing and recorded no failure, so every call, and every call waiting on the mint, minted again.
    """
    auth = _AttachesUndeclared()
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=auth, http=HttpOptions(transport=fake))

    results = await asyncio.gather(*(built.get("x", expect=nothing) for _ in range(5)), return_exceptions=True)
    with pytest.raises(TypeError, match=r"^_AttachesUndeclared\.attach set x-undeclared"):
        await built.get("x", expect=nothing)

    assert [type(result) for result in results] == [TypeError] * 5
    assert (auth.mints, fake.calls) == (1, ())


class _MintsSendable(CachedTokenAuth):
    """A token auth whose token endpoint answers with a token a header can carry, counting its mints."""

    def __init__(self) -> None:
        """Start with no mints."""
        self.mints = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        yield Minted("token", 3600.0)


async def test_a_held_token_no_header_can_carry_is_dropped() -> None:
    """Drop a seeded token the default ``attach`` refuses, so the next call mints afresh rather than failing too.

    A held token skipped the check made under the mint lock, and a refusal of it kept it held, so every call failed
    with an error saying the token was dropped.
    """
    auth = _MintsSendable()
    auth.seed(Minted(_UNSENDABLE, 3600.0))
    fake = FakeTransport().reply("GET", "/v1/x", 200)
    built = Client(base_url=_BASE, auth=auth, http=HttpOptions(transport=fake))

    with pytest.raises(ResponseParseError, match=r"unusable token: .*, so it is not kept$"):
        await built.get("x", expect=nothing)
    await built.get("x", expect=nothing)

    [sent] = fake.calls
    assert (auth.mints, sent.headers["authorization"]) == (1, "Bearer token")
