# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Snapshots of what a client reports, per scenario: its event sequence, and its OpenTelemetry span.

Both are contracts an observer or a dashboard is built on, so a change to either shows as a reviewed diff of
``__snapshots__/test_snapshots.ambr``. Call ids and durations differ from run to run and are excluded.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx2
import pytest
from hishel import AsyncSqliteStorage
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from syrupy.filters import props

from headgate import BreakerPolicy, CallPolicy, ClientError, HttpCache, Rate, RateBudget, RetryPolicy, nothing
from headgate.otel import OpenTelemetryObserver
from headgate.retry import Backoff, Hedge
from headgate.testing import FakeTransport, TestClock
from headgate.timing import Timing, current_timing, timing_override
from tests.cache._helpers import FaultyStorage, every_get_rules
from tests.observe._support import RATE, client
from tests.support.events import Recorder
from tests.support.timing import built_on

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from syrupy.assertion import SnapshotAssertion

    from headgate import Client, Middleware
    from headgate.events import Observer


@dataclasses.dataclass(frozen=True, slots=True)
class _Hooks:
    """What a scenario's clients report to and run: their observers, and their middleware."""

    observers: tuple[Observer, ...]
    middleware: tuple[Middleware, ...] = ()

    def client(
        self, fake: FakeTransport, *, policy: CallPolicy | None = None, rate: Rate | RateBudget = RATE
    ) -> Client:
        """Build a client over *fake* reporting to these observers and running this middleware."""
        return client(fake, *self.observers, policy=policy, rate=rate, middleware=self.middleware)


type _Scenario = Callable[[_Hooks, AsyncSqliteStorage], Awaitable[None]]


def _half_jitter() -> float:
    """Return the middle of the jitter range, so each backoff wait is half its nominal value."""
    return 0.5


#: Send each call once, so a scenario's second call shows what the first left behind.
_ONCE = CallPolicy(retry=None)

_DEPRECATED = {"Deprecation": "@1688169599", "Sunset": "Sun, 30 Jun 2024 23:59:59 GMT"}


async def _call(built: Client, times: int = 1) -> None:
    """Make *times* ``GET x`` calls on *built*, swallowing the ``ClientError`` a scenario may end in."""
    for _ in range(times):
        with contextlib.suppress(ClientError):
            await built.get("x", expect=nothing)


async def _plain(hooks: _Hooks, _storage: AsyncSqliteStorage) -> None:
    """Make one call, answered at once."""
    await _call(hooks.client(FakeTransport().reply("GET", "/v1/x")))


async def _retried(hooks: _Hooks, _storage: AsyncSqliteStorage) -> None:
    """Make one call, answered on its third attempt, backing off by a fixed jitter so the delays are reproducible."""
    policy = CallPolicy(retry=RetryPolicy(backoff=Backoff()))
    with timing_override(replace(current_timing(), random=_half_jitter)):
        built = hooks.client(FakeTransport().reply("GET", "/v1/x", 503, 502, 200), policy=policy)
    await _call(built)


async def _rate_limited(hooks: _Hooks, _storage: AsyncSqliteStorage) -> None:
    """Make one call the server rate-limits, then a second call that waits out the pause it put on the budget.

    The budget is real and runs on a test clock (the scenario is marked ``call_policy``), so the pause shows as
    the first call's ``pushback`` and the second call's ``paused`` wait.
    """
    clock = TestClock()
    limited = httpx2.Response(429, headers={"Retry-After": "1"})
    budget = built_on(
        Timing(clock=clock, sleep=clock.sleep, wall_clock=clock), lambda: RateBudget(Rate.per_second(1000))
    )
    with clock.install():
        built = hooks.client(FakeTransport().reply("GET", "/v1/x", limited, 200), rate=budget, policy=_ONCE)
    await _call(built, times=2)


async def _hedged(hooks: _Hooks, _storage: AsyncSqliteStorage) -> None:
    """Make one call whose first send hangs, so a hedge goes out after ``after`` seconds and answers."""

    async def hangs(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.Event().wait()
        raise AssertionError

    clock = TestClock()
    policy = CallPolicy(retry=RetryPolicy(hedge=Hedge(after=0.5)))
    with clock.install():
        built = hooks.client(FakeTransport().reply("GET", "/v1/x", hangs, 200), policy=policy)
    await _call(built)


async def _cache_hit(hooks: _Hooks, storage: AsyncSqliteStorage) -> None:
    """Make two calls for one cacheable resource, the second served from the cache."""
    fresh = httpx2.Response(200, content=b"cached", headers={"Cache-Control": "max-age=60"})
    policy = CallPolicy(cache=HttpCache(**every_get_rules(), storage=storage, ttl=None))
    await _call(hooks.client(FakeTransport().reply("GET", "/v1/x", fresh), policy=policy), times=2)


async def _cache_degraded(hooks: _Hooks, storage: AsyncSqliteStorage) -> None:
    """Make one call whose cache storage fails, so it is handed to the network."""
    broken = FaultyStorage(storage, OSError("disk gone"), failing="get_entries")
    policy = CallPolicy(cache=HttpCache(**every_get_rules(), storage=broken, ttl=None))
    await _call(hooks.client(FakeTransport().reply("GET", "/v1/x"), policy=policy))


async def _breaker_opening(hooks: _Hooks, _storage: AsyncSqliteStorage) -> None:
    """Fail once, opening the host's breaker, then make a call it refuses."""
    policy = CallPolicy(retry=RetryPolicy(attempts=1), breaker=BreakerPolicy(failure_threshold=1))
    built = hooks.client(FakeTransport().reply("GET", "/v1/x", 503), policy=policy)
    await _call(built, times=2)


async def _deprecated(hooks: _Hooks, _storage: AsyncSqliteStorage) -> None:
    """Make one call to an endpoint announcing its deprecation and sunset."""
    await _call(hooks.client(FakeTransport().reply("GET", "/v1/x", httpx2.Response(200, headers=_DEPRECATED))))


_SCENARIOS: dict[str, _Scenario] = {
    "plain": _plain,
    "retried": _retried,
    "rate_limited": _rate_limited,
    "hedged": _hedged,
    "cache_hit": _cache_hit,
    "cache_degraded": _cache_degraded,
    "breaker_opening": _breaker_opening,
    "deprecated": _deprecated,
}


#: The scenarios whose subject is the rate budget's own wait, which the suite otherwise makes a no-op.
_REAL_BUDGET = frozenset({"rate_limited"})

_PARAMS = [
    pytest.param(name, marks=pytest.mark.call_policy) if name in _REAL_BUDGET else pytest.param(name)
    for name in sorted(_SCENARIOS)
]


@pytest.mark.parametrize("scenario", _PARAMS)
async def test_the_event_sequence_matches_the_snapshot(
    scenario: str, storage: AsyncSqliteStorage, snapshot: SnapshotAssertion
) -> None:
    """Check the scenario's events, in order, field by field, with ids and durations excluded."""
    recorder = Recorder()
    await _SCENARIOS[scenario](_Hooks((recorder,)), storage)
    sequence = [{"event": type(event).__name__, **dataclasses.asdict(event)} for event in recorder.events]
    assert sequence == snapshot(exclude=props("call_id", "elapsed"))


@pytest.mark.parametrize("scenario", _PARAMS)
async def test_the_spans_match_the_snapshot(
    scenario: str, storage: AsyncSqliteStorage, snapshot: SnapshotAssertion
) -> None:
    """Check the name, kind, status and attributes of each span the scenario's calls produce."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    observer = OpenTelemetryObserver(tracer_provider=provider, meter_provider=NoOpMeterProvider())
    await _SCENARIOS[scenario](_Hooks((observer,), (observer,)), storage)
    provider.shutdown()
    spans = [
        {
            "name": span.name,
            "kind": span.kind.name,
            "status": span.status.status_code.name,
            "attributes": dict(span.attributes or {}),
        }
        for span in exporter.get_finished_spans()
    ]
    assert spans == snapshot
