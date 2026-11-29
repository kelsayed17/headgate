# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""What the per-host circuit breaker counts, and who it lets through, tested through ``Client``.

The breaker stops calling a host that is failing and finds out cheaply when it has recovered. These properties depend
on the seam (what ``_sent`` marks, and that the tracked block spans the body read) as much as on the state machine, so
they are driven end-to-end rather than against the breaker object:

* a cancelled request is neither a success nor a failure: the caller gave up, the host said nothing. A
  ``CancelledError`` is what every ``asyncio.wait_for`` around a client call raises;
* a request the call's own deadline cuts off on the network is a timeout, and counts: an origin that hangs is failing;
* when the cooldown elapses exactly one request is admitted to test the host, not every request that is waiting;
* a cancelled probe frees the slot again, or the breaker would refuse everything forever;
* a failure while reading the body counts, like any other transport failure. The body is read after the response
  headers arrive, so a breaker around the transport alone would have seen a success;
* a retried fetch is one verdict, and a failure the host never saw (an auth flow, the size cap, a cache hit) is none.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import (
    Auth,
    BreakerPolicy,
    CallPolicy,
    Client,
    ClientError,
    ClientTimeoutError,
    HttpOptions,
    Rate,
    RetryPolicy,
    TransportError,
    UpstreamStatusError,
)
from headgate.breaker import BreakerRegistry, BreakerState
from headgate.breaker._registry import table_of
from headgate.errors import CircuitOpenError, ClientConfigurationError, ResponseTooLargeError
from headgate.retry import Backoff, Hedge
from headgate.testing import TestClock, breakers_of, policy_disabled
from tests.support.responses import RESPONSE

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from headgate import Next
    from headgate.breaker._breaker import CircuitBreaker

_HOST = "api.example"
_URL = f"https://{_HOST}"

#: The fixture breaker's threshold, and one less: the most failures it holds while closed.
_THRESHOLD = 5
_BELOW_THRESHOLD = _THRESHOLD - 1

#: The fixture breaker's cooldown, and a sleep that outlasts it.
_COOLDOWN = 0.05
_PAST_COOLDOWN = 0.06

#: How long a caller waits on a hanging request before giving up.
_CALLER_TIMEOUT = 0.05

#: The deadline of a call whose origin hangs.
_DEADLINE = 0.05

#: How many callers race for the probe slot once the cooldown elapses.
_RACERS = 3

#: Attempts a retrying client makes per fetch.
_ATTEMPTS = 3

#: More refusals than the threshold, to show none of them counts.
_MORE_THAN_THRESHOLD = _THRESHOLD + 1


class _ScriptedTransport(httpx2.AsyncBaseTransport):
    """Serves scripted statuses; ``hang=True`` never answers at all."""

    def __init__(self, *statuses: int, hang: bool = False) -> None:
        """Serve *statuses* in order (the last repeats), 200 when none are given."""
        self._statuses = list(statuses) or [200]
        self._hang = hang
        self.calls = 0

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.calls += 1
        if self._hang:
            await asyncio.sleep(3600)
        status = self._statuses[min(self.calls - 1, len(self._statuses) - 1)]
        return httpx2.Response(status, content=b"{}")


class _TruncatedBodyStream(httpx2.AsyncByteStream):
    """A body that dies after the first chunk — the shape a dropped connection takes."""

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{"
        msg = "connection dropped mid-body"
        raise httpx2.ReadError(msg)


class _TruncatedBodyTransport(httpx2.AsyncBaseTransport):
    """Answer 200 with a body that dies mid-read."""

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=_TruncatedBodyStream(), headers={"content-type": "application/json"})


#: The registry every client below but the last test's shares, so the fixture breaker is theirs.
_SHARED = BreakerRegistry(BreakerPolicy(failure_threshold=_THRESHOLD, recovery_timeout=_COOLDOWN))

#: The policy of every client below but the last test's: the fixture breaker's threshold, cooldown and registry.
_FAST_BREAKER = _SHARED


@pytest.fixture
def breaker() -> CircuitBreaker:
    """Return the test host's breaker for :data:`_FAST_BREAKER`, fast-recovering (the default is 60s).

    The shared registry is cleared first, so no state carries in from an earlier test. The cooldown is 50 ms rather
    than the 1 ms ``test_breaker.py`` uses, so that a test asserting a healthy client is not refused cannot pass on a
    breaker that opened and whose cooldown already elapsed, admitting the request as a probe.
    """
    _SHARED.clear()
    return table_of(_SHARED).breaker_for(_URL)


async def _fail(client: Client, times: int) -> None:
    """Make *times* requests that each fail with a ``ClientError``."""
    for _ in range(times):
        with pytest.raises(ClientError):
            await client.get("x", expect=RESPONSE)


async def test_a_cancelled_request_neither_counts_nor_resets(breaker: CircuitBreaker) -> None:
    """Leave the record alone when the caller's own timeout cancels a request: it says nothing about the host."""
    client = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(503)),
    )
    await _fail(client, _BELOW_THRESHOLD)
    assert breaker.failure_count == _BELOW_THRESHOLD

    hanging = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(hang=True)),
    )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(hanging.get("x", expect=RESPONSE), timeout=_CALLER_TIMEOUT)

    assert breaker.failure_count == _BELOW_THRESHOLD, "a cancelled call must not reset the failures already recorded"
    assert breaker.state is BreakerState.CLOSED

    await _fail(client, 1)
    assert breaker.state is BreakerState.OPEN, "the 5th real failure must still open the breaker"


async def test_only_one_request_probes_a_recovered_host(breaker: CircuitBreaker) -> None:
    """Admit a single probe once half-open, not every caller that happened to be waiting."""
    transport = _ScriptedTransport(503)
    client = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=transport),
    )
    await _fail(client, _THRESHOLD)
    assert breaker.state is BreakerState.OPEN
    calls_before = transport.calls

    await asyncio.sleep(_PAST_COOLDOWN)
    results = await asyncio.gather(*(client.get("x", expect=RESPONSE) for _ in range(_RACERS)), return_exceptions=True)

    assert transport.calls == calls_before + 1, "exactly one probe reaches the host"
    assert all(isinstance(r, ClientError) for r in results), "the probe fails on a 503, the rest are refused"


async def test_a_cancelled_probe_frees_the_slot(breaker: CircuitBreaker) -> None:
    """Free the slot when the probe is cancelled, or the breaker waits forever on a probe that never reports."""
    failing = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(503)),
    )
    await _fail(failing, _THRESHOLD)
    await asyncio.sleep(_PAST_COOLDOWN)

    hanging = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(hang=True)),
    )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(hanging.get("x", expect=RESPONSE), timeout=_CALLER_TIMEOUT)  # takes the probe slot

    healthy = _ScriptedTransport(200)
    recovered = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=healthy),
    )
    resp = await recovered.get("x", expect=RESPONSE)

    assert resp.status_code == httpx2.codes.OK, "the next caller must be admitted as the probe"
    assert healthy.calls == 1
    assert breaker.state is BreakerState.CLOSED


async def test_a_body_read_failure_counts_as_a_failure(breaker: CircuitBreaker) -> None:
    """Count a connection dying mid-body: the breaker sees the whole fetch, not just the headers.

    The client streams the response and caps the body afterwards, so a connection that dies mid-body raises after any
    layer wrapped around the transport has already seen a 200.
    """
    client = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_TruncatedBodyTransport()),
    )

    with pytest.raises(TransportError):
        await client.get("x", expect=RESPONSE)

    assert breaker.failure_count == 1


class _HangingBodyTransport(httpx2.AsyncBaseTransport):
    """Answer 200 with a body that sends one chunk and then never another."""

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=_HangingBodyStream())


class _HangingBodyStream(httpx2.AsyncByteStream):
    """A body whose sender stalls after the first chunk."""

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{"
        await asyncio.sleep(3600)


class _StallingMiddleware:
    """A middleware that stalls before the send, as a slow middleware would: the request never reaches the network."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Stall until the deadline cuts the call off: the future is never resolved, and nothing is sent."""
        del request, call_next
        return await asyncio.Future[httpx2.Response]()


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param(_ScriptedTransport(hang=True), id="no-head"),
        pytest.param(_HangingBodyTransport(), id="stalled-body"),
    ],
)
async def test_a_call_its_deadline_cuts_off_on_the_wire_counts_as_a_failure(
    breaker: CircuitBreaker, transport: httpx2.AsyncBaseTransport
) -> None:
    """Count an origin that hangs, as a timeout: the call's deadline, not httpx2's own timeout, is what ends it."""
    client = Client(
        base_url=_URL,
        policy=CallPolicy(
            rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER, deadline=_DEADLINE
        ),
        http=HttpOptions(transport=transport),
    )

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        await client.get("x", expect=RESPONSE)

    assert breaker.failure_count == 1


async def test_a_deadline_passing_before_the_send_counts_nothing(breaker: CircuitBreaker) -> None:
    """Leave the breaker alone when the deadline passes before the send: the origin was never asked."""
    transport = _ScriptedTransport(200)
    client = Client(
        base_url=_URL,
        policy=CallPolicy(
            rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER, deadline=_DEADLINE
        ),
        http=HttpOptions(transport=transport),
        middleware=(_StallingMiddleware(),),
    )

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        await client.get("x", expect=RESPONSE)

    assert transport.calls == 0
    assert breaker.failure_count == 0


class _SpendsTestTime:
    """A middleware that spends *seconds* of the test clock before it sends, as a rate-budget turn or a mint would."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, clock: TestClock, seconds: float) -> None:
        """Spend *seconds* of *clock* before each send."""
        self._clock = clock
        self._seconds = seconds

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Wait, then send *request* on."""
        await self._clock.sleep(self._seconds)
        return await call_next(request)


class _HangsOnTheTestClock(httpx2.AsyncBaseTransport):
    """An origin that hangs, asleep on the test clock, so the call's deadline cuts it off at the deadline's reading."""

    def __init__(self, clock: TestClock) -> None:
        """Hang on *clock*."""
        self._clock = clock

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        await self._clock.sleep(3600.0)
        return httpx2.Response(200)


@pytest.mark.parametrize(("spent", "failures"), [(3.0, 0), (2.0, 1)], ids=["most-spent-before-the-send", "most-left"])
async def test_a_deadline_cut_counts_only_when_the_attempt_held_most_of_the_deadline(
    spent: float, failures: int
) -> None:
    """Count an attempt the deadline cut off only when it was sent with at least half the call's deadline left.

    An attempt the client's own side sent with a sliver of the deadline left (after a rate-budget turn, a middleware or
    a mint) was cut off and counted, so a healthy origin's breaker opened behind a paced budget.
    """
    clock = TestClock()
    with clock.install():
        client = Client(
            base_url=_URL,
            policy=CallPolicy(
                rate=Rate.per_second(1000), retry=RetryPolicy(attempts=1), breaker=BreakerPolicy(), deadline=5.0
            ),
            http=HttpOptions(transport=_HangsOnTheTestClock(clock)),
            middleware=(_SpendsTestTime(clock, spent),),
        )

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        await client.get("x", expect=RESPONSE)

    registry = breakers_of(client)
    assert registry is not None
    assert table_of(registry).breaker_for(_URL).failure_count == failures


class _TimesOutThenHangs(httpx2.AsyncBaseTransport):
    """An origin whose first answer times out after *spent* seconds of the test clock, and that hangs after it."""

    def __init__(self, clock: TestClock, spent: float) -> None:
        """Time out once after *spent* seconds of *clock*, then hang on it."""
        self._clock = clock
        self._spent = spent
        self.sends = 0

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sends += 1
        await self._clock.sleep(self._spent if self.sends == 1 else 3600.0)
        msg = "the origin did not answer in time"
        raise httpx2.ReadTimeout(msg, request=request)


async def test_a_deadline_cut_counts_when_the_calls_first_send_held_most_of_the_deadline() -> None:
    """Count an origin that hangs on a retry, its first send having gone out with the whole deadline left.

    Only the last attempt was judged, and a retry goes out after the attempts before it spent the deadline on the
    origin, so an origin that hangs was never counted once the call had retried, under the default policy too.
    """
    clock = TestClock(random=lambda: 1.0)
    origin = _TimesOutThenHangs(clock, 2.0)
    retry = RetryPolicy(attempts=2, backoff=Backoff(factor=1.0, max_wait=1.0))
    with clock.install():
        client = Client(
            base_url=_URL,
            policy=CallPolicy(rate=Rate.per_second(1000), retry=retry, breaker=BreakerPolicy(), deadline=5.0),
            http=HttpOptions(transport=origin),
        )

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        await client.get("x", expect=RESPONSE)

    registry = breakers_of(client)
    assert registry is not None
    assert (origin.sends, table_of(registry).breaker_for(_URL).failure_count) == (2, 1)


class _ThrottlesThenHangs(httpx2.AsyncBaseTransport):
    """An origin that answers its first request with a 429 asking for *wait* seconds, then hangs on the test clock."""

    def __init__(self, clock: TestClock, wait: float) -> None:
        """Throttle once for *wait* seconds, then hang on *clock*."""
        self._clock = clock
        self._wait = wait
        self.sends = 0

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sends += 1
        if self.sends == 1:
            return httpx2.Response(429, headers={"retry-after-ms": str(int(self._wait * 1000))})
        await self._clock.sleep(3600.0)
        return httpx2.Response(200)


async def test_a_deadline_cut_after_a_429_counts_only_the_time_since_the_wait_it_asked_for() -> None:
    """Record nothing for a retry the deadline cut short after the wait a 429 asked for left it a sliver.

    A 429 records nothing, but the wait it asked for was counted as the origin's, so an origin that throttled and then
    answered slowly opened its breaker.
    """
    clock = TestClock(random=lambda: 1.0)
    origin = _ThrottlesThenHangs(clock, 0.6)
    with clock.install():
        client = Client(
            base_url=_URL,
            policy=CallPolicy(
                rate=Rate.per_second(1000), retry=RetryPolicy(attempts=2), breaker=BreakerPolicy(), deadline=1.0
            ),
            http=HttpOptions(transport=origin),
        )

    with pytest.raises(ClientTimeoutError, match="deadline exceeded"):
        await client.get("x", expect=RESPONSE)

    registry = breakers_of(client)
    assert registry is not None
    assert (origin.sends, table_of(registry).breaker_for(_URL).failure_count) == (2, 0)


class _HangsWhileItsHedgeIsThrottled(httpx2.AsyncBaseTransport):
    """An origin that hangs on the first request, on the test clock, and answers the hedge beside it with a 429."""

    def __init__(self, clock: TestClock) -> None:
        """Hang on *clock*."""
        self._clock = clock
        self.sends = 0

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sends += 1
        if self.sends == 1:
            await self._clock.sleep(3600.0)
        return httpx2.Response(429, headers={"retry-after-ms": "100"})


async def test_a_429_to_a_hedge_leaves_the_hanging_first_send_counted() -> None:
    """Count an origin that hangs on the first send, though the hedge sent beside it got a 429.

    The 429 forgot the call's first send while that send was still on the network, so the deadline's cut of it
    recorded nothing.
    """
    clock = TestClock(random=lambda: 1.0)
    origin = _HangsWhileItsHedgeIsThrottled(clock)
    retry = RetryPolicy(attempts=2, budget=None, hedge=Hedge(after=0.3))
    with clock.install():
        client = Client(
            base_url=_URL,
            policy=CallPolicy(rate=Rate.per_second(1000), retry=retry, breaker=BreakerPolicy(), deadline=1.0),
            http=HttpOptions(transport=origin),
        )

    with pytest.raises(ClientError):
        await client.get("x", expect=RESPONSE)

    registry = breakers_of(client)
    assert registry is not None
    assert (origin.sends, table_of(registry).breaker_for(_URL).failure_count) == (2, 1)


async def test_a_retried_request_counts_one_failure(breaker: CircuitBreaker) -> None:
    """Record one verdict per fetch, however many times the retry layer re-sent it."""
    transport = _ScriptedTransport(503)
    client = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=_ATTEMPTS), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=transport),
    )

    with pytest.raises(UpstreamStatusError):
        await client.get("x", expect=RESPONSE)

    assert transport.calls == _ATTEMPTS, "every attempt reached the wire"
    assert breaker.failure_count == 1, "but one failure against the host"


class _RefusingAuth(Auth):
    """An auth flow that fails to mint, for a configuration reason the host never saw."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"refusing"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        """Refuse before anything is sent: the flow raises before it yields a request."""
        msg = "rotated credential refused"
        raise ClientConfigurationError(msg, source="test")
        yield request  # unreachable: the yield makes this the async generator a flow is


class _CachedHitTransport(httpx2.AsyncBaseTransport):
    """Serve what a cache hit looks like to the client: a 200 carrying hishel's from-cache report."""

    def __init__(self) -> None:
        """Start with no calls served."""
        self.calls = 0

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.calls += 1
        return httpx2.Response(
            200, content=b"{}", extensions={"caching": {"from_cache": True, "revalidated": False, "stored": False}}
        )


async def test_an_auth_flow_failure_does_not_open_the_breaker_for_the_host(breaker: CircuitBreaker) -> None:
    """Leave the breaker alone on a refused token mint: counting it would open the breaker for every client."""
    refusing = Client(
        base_url=_URL,
        auth=_RefusingAuth(),
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(200)),
    )
    for _ in range(_MORE_THAN_THRESHOLD):
        with pytest.raises(ClientConfigurationError):
            await refusing.get("x", expect=RESPONSE)

    assert breaker.failure_count == 0
    healthy = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(200)),
    )
    assert (await healthy.get("x", expect=RESPONSE)).status_code == httpx2.codes.OK, (
        "a correctly configured client on the host is not refused"
    )


async def test_an_oversized_body_does_not_count_against_the_host(breaker: CircuitBreaker) -> None:
    """Leave the breaker alone on a body over the size cap: the cap is the client's own limit."""
    client = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(200), max_response_bytes=1),
    )
    for _ in range(_MORE_THAN_THRESHOLD):
        with pytest.raises(ResponseTooLargeError):
            await client.get("x", expect=RESPONSE)

    assert breaker.failure_count == 0
    assert breaker.state is BreakerState.CLOSED


async def test_a_cache_hit_neither_resets_failures_nor_closes_a_probe(breaker: CircuitBreaker) -> None:
    """Treat a cache hit as untested: it neither wipes the failure count nor closes a probe the host never saw."""
    failing = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_ScriptedTransport(503)),
    )
    cached = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=_CachedHitTransport()),
    )

    await _fail(failing, _BELOW_THRESHOLD)
    await cached.get("x", expect=RESPONSE)
    assert breaker.failure_count == _BELOW_THRESHOLD, "the hit must not wipe the failures already recorded"

    await _fail(failing, 1)
    assert breaker.state is BreakerState.OPEN
    await asyncio.sleep(_PAST_COOLDOWN)

    await cached.get("x", expect=RESPONSE)  # takes the probe slot, but tests nothing
    assert breaker.state is not BreakerState.CLOSED

    healthy = _ScriptedTransport(200)
    recovered = Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=_FAST_BREAKER),
        http=HttpOptions(transport=healthy),
    )
    await recovered.get("x", expect=RESPONSE)
    assert healthy.calls == 1, "the next caller is admitted as the real probe"
    assert breaker.state is BreakerState.CLOSED


async def test_an_opted_out_client_is_not_refused_by_a_breaker_another_client_opened() -> None:
    """Skip the registry read, not only the recording, with ``breaker=None`` and with policy off.

    A registry the clients share is keyed by origin, so a client that merely stopped recording would still be refused
    by a breaker another client opened on the same host. Runs on the default 60s breaker rather than the ``breaker``
    fixture: a 50ms cooldown could elapse mid-test and admit the control below as a probe.
    """
    shared = BreakerRegistry()
    policy = CallPolicy(retry=RetryPolicy(attempts=1), breaker=shared)
    await _fail(
        Client(
            base_url=_URL,
            policy=dataclasses.replace(policy, rate=Rate.per_second(2)),
            http=HttpOptions(transport=_ScriptedTransport(503)),
        ),
        _THRESHOLD,
    )
    assert [breaker.state for breaker in table_of(shared).breakers(_URL)] == [BreakerState.OPEN]

    refused = _ScriptedTransport(200)
    with pytest.raises(CircuitOpenError):
        await Client(
            base_url=_URL,
            policy=dataclasses.replace(policy, rate=Rate.per_second(2)),
            http=HttpOptions(transport=refused),
        ).get("x", expect=RESPONSE)
    assert refused.calls == 0, "control: a client that consults the breaker is refused"

    no_breaker = _ScriptedTransport(200)
    await Client(
        base_url=_URL,
        policy=CallPolicy(rate=Rate.per_second(2), retry=RetryPolicy(attempts=1), breaker=None),
        http=HttpOptions(transport=no_breaker),
    ).get("x", expect=RESPONSE)
    policy_off = _ScriptedTransport(200)
    with policy_disabled():
        policy_off_client = Client(
            base_url=_URL,
            policy=dataclasses.replace(policy, rate=Rate.per_second(2)),
            http=HttpOptions(transport=policy_off),
        )
    await policy_off_client.get("x", expect=RESPONSE)

    assert no_breaker.calls == 1, "breaker=None must reach the network"
    assert policy_off.calls == 1, "a policy-off client must reach the network"
