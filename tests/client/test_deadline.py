# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The deadline: one bound on a whole logical call, from the policy, a route, or the call itself.

A network that never answers stands in for every way a call can run long (a hung read, retries, rate-budget waits): the
deadline cancels whatever is in flight and the call raises ``ClientTimeoutError``. An attempt it cuts off on the
network is a host that did not answer in time, so the breaker counts it as a timeout.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import (
    CachedTokenAuth,
    CallPolicy,
    Client,
    ClientTimeoutError,
    HttpOptions,
    Json,
    Minted,
    Rate,
    Route,
    nothing,
)
from headgate._core import CallContext
from headgate.testing import TestClock
from tests.support.breakers import failures

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from headgate import Next

_HOST = "slow.example.test"
_SHORT = 0.05
#: How long the slow network takes to answer: longer than the short deadline, short enough not to slow the suite.
_SLOW = 0.15


class _Network(httpx2.AsyncBaseTransport):
    """A network that answers 200 after *delay* seconds of real time."""

    def __init__(self, delay: float) -> None:
        """Answer after *delay*."""
        self._delay = delay

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(self._delay)
        return httpx2.Response(200)


def _client(policy: CallPolicy, delay: float = 3600.0) -> Client:
    """Build a client over a network that answers after *delay* seconds."""
    return Client(
        base_url=f"https://{_HOST}",
        policy=dataclasses.replace(policy, rate=Rate.per_second(1000)),
        http=HttpOptions(transport=_Network(delay)),
    )


async def test_the_policy_deadline_bounds_a_call_that_hangs() -> None:
    """Raise ``ClientTimeoutError`` naming the request once the policy's deadline passes, and charge the host."""
    client = _client(CallPolicy(deadline=_SHORT, retry=None))

    with pytest.raises(ClientTimeoutError, match="deadline exceeded") as raised:
        await client.get("series", expect=nothing)

    error = raised.value
    assert (error.method, error.url, error.attempts) == ("GET", "series", 1)
    assert error.retryable is False
    assert failures(client, _HOST) == 1, "the host never answered the attempt the deadline cut off"


class _MintsForever(CachedTokenAuth):
    """A mint whose token never comes, so a call's deadline passes while its auth mints, before anything is sent."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        await asyncio.Event().wait()
        yield Minted("never", 60.0)


async def test_a_deadline_passing_while_the_auth_mints_is_retryable() -> None:
    """Say ``retryable`` for a call whose deadline passed before anything of it was sent: sending it again is safe.

    It is a POST without an idempotency key, which is safe to send again only because nothing of it was sent.
    """
    client = Client(base_url=f"https://{_HOST}", auth=_MintsForever(), http=HttpOptions(transport=_Network(0.0)))

    with pytest.raises(ClientTimeoutError, match="deadline exceeded") as raised:
        await client.post("orders", expect=nothing, body=Json({"sku": "a"}), deadline=_SHORT)

    error = raised.value
    assert (error.attempts, error.sent, error.retryable) == (0, False, True)


class _HoldsTheRedirect:
    """A middleware that passes a call's first send on, and holds its redirect until the deadline cancels it."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Hold any send but the first, to ``/orders``."""
        if request.url.path != "/orders":
            await asyncio.Event().wait()
        return await call_next(request)


async def test_a_deadline_passing_once_part_of_the_call_was_sent_keeps_the_verdict_on_it() -> None:
    """Leave ``retryable`` to the retry policy's verdict once a send of the call reached the server.

    The POST's first send was answered with a redirect, and the deadline passed while the redirect's send waited in a
    middleware: the POST reached the server, so without an idempotency key it is not safe to send again.
    """
    network = httpx2.MockTransport(lambda _r: httpx2.Response(307, headers={"Location": "/orders/new"}))
    client = Client(base_url=f"https://{_HOST}", http=HttpOptions(transport=network), middleware=(_HoldsTheRedirect(),))

    with pytest.raises(ClientTimeoutError, match="before attempt 2 was sent") as raised:
        await client.post("orders", expect=nothing, body=Json({"sku": "a"}), deadline=_SHORT)

    assert (raised.value.sent, raised.value.retryable) == (True, False)


class _ConnectsThenHangs(httpx2.AsyncBaseTransport):
    """A network that obtains a connection for the attempt, then writes none of it and never answers."""

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        CallContext.of(request).progress.mark_connected()
        return await asyncio.Future[httpx2.Response]()  # never resolved: the deadline cancels it


async def test_a_deadline_cutting_off_an_attempt_on_the_network_keeps_the_verdict_though_nothing_was_written() -> None:
    """Leave ``retryable`` to the verdict on the call for an attempt the deadline cut off once it was on the network.

    The attempt had its connection and had written no byte, so ``sent`` is ``False``; it was still a send the host did
    not answer in time, judged as one the deadline cut off rather than as one that never left.
    """
    client = Client(base_url=f"https://{_HOST}", http=HttpOptions(transport=_ConnectsThenHangs()))

    with pytest.raises(ClientTimeoutError, match="deadline exceeded after") as raised:
        await client.post("orders", expect=nothing, body=Json({"sku": "a"}), deadline=_SHORT)

    assert (raised.value.attempts, raised.value.sent, raised.value.retryable) == (1, False, False)


async def test_a_route_deadline_applies_to_its_paths() -> None:
    """Bound a matching path by its route's deadline, though the policy allows longer."""
    client = _client(CallPolicy(routes=(Route("/reports", deadline=_SHORT),)))

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        await client.get("reports/daily", expect=nothing)


async def test_a_calls_own_deadline_wins() -> None:
    """Bound a call by its own ``deadline=``, over its route's and the policy's."""
    client = _client(CallPolicy(routes=(Route("/reports", deadline=60.0),)))

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        await client.get("reports/daily", expect=nothing, deadline=_SHORT)


async def test_deadline_none_lifts_the_policy_deadline_for_one_call() -> None:
    """Let a call with ``deadline=None`` run past the policy's deadline."""
    client = _client(CallPolicy(deadline=_SHORT), delay=_SLOW)

    await client.get("series", expect=nothing, deadline=None)

    with pytest.raises(ClientTimeoutError):
        await client.get("series", expect=nothing)


@pytest.mark.parametrize("deadline", [0.0, -1.0, float("nan")])
async def test_a_calls_deadline_must_be_positive(deadline: float) -> None:
    """Refuse a call's deadline that is not positive, before anything is sent."""
    client = _client(CallPolicy())
    with pytest.raises(ValueError, match="deadline"):
        await client.get("series", expect=nothing, deadline=deadline)


class _HourLongNetwork(httpx2.AsyncBaseTransport):
    """A network that lets *spent* seconds pass on *clock*, then never answers."""

    def __init__(self, clock: TestClock, spent: float) -> None:
        """Advance *clock* by *spent* on each send."""
        self._clock = clock
        self._spent = spent

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self._clock.advance(self._spent)
        return await asyncio.Future[httpx2.Response]()  # never resolved: the deadline cancels it


@pytest.mark.parametrize(
    ("spent", "written"),
    [
        pytest.param(1234.0, "1234s", id="long"),
        pytest.param(2.5, "2.5s", id="fraction"),
        pytest.param(0.0, "0s", id="none"),
        pytest.param(1.004, "1s", id="rounded"),
    ],
)
async def test_the_deadline_message_writes_the_elapsed_time_plainly(spent: float, written: str) -> None:
    """Write the elapsed time to the hundredth, never in scientific notation, without trailing zeros."""
    with TestClock().install() as clock:
        client = Client(
            base_url=f"https://{_HOST}",
            policy=CallPolicy(rate=Rate.per_second(1000), deadline=_SHORT, retry=None),
            http=HttpOptions(transport=_HourLongNetwork(clock, spent)),
        )
        with pytest.raises(ClientTimeoutError) as raised:
            await client.get("series", expect=nothing)

    assert str(raised.value).endswith(f"deadline exceeded after {written}")
