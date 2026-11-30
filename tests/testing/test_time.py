# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``TestClock`` and ``instant_waits``: time a test drives, through the timing clients are built with."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import email.utils
import functools
import math
import pickle
import re
import time
from types import MethodType
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

import httpx2
import pytest

import headgate.testing
import headgate.timing
from headgate import (
    BreakerPolicy,
    CallPolicy,
    Client,
    ClientTimeoutError,
    HttpOptions,
    Rate,
    RateBudget,
    RetryPolicy,
    Route,
    UpstreamStatusError,
    nothing,
)
from headgate._core import Timing as CoreTiming
from headgate._core import current_timing, keep_deadline
from headgate.breaker import BreakerRegistry
from headgate.breaker._breaker import CircuitBreaker
from headgate.breaker._registry import table_of
from headgate.events import RateLimited
from headgate.retry import Backoff, RetryBudget, RetryShare
from headgate.retry._policy import ledger_of
from headgate.testing import (
    FakeTransport,
    FaultyTransport,
    Respond,
    Slow,
    TestClock,
    budget_for,
    instant_waits,
    policy_disabled,
)
from headgate.testing._time import _SETTLE_TURNS
from headgate.timing import Timing
from tests.support.events import Recorder

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterator

_START = 100.0
_STEP = 2.5
#: What a clock's step takes, as its refusal says.
_STEP_WANTED = "a finite number of seconds, 0 or more: a clock only moves forward"
#: A backoff whose waits are exactly ``factor * 2**retry`` under a clock whose jitter always draws 1.
_EXACT_BACKOFF = Backoff(factor=1.0, max_wait=60.0)


def test_the_clock_reads_what_it_was_moved_to() -> None:
    """Read the start, then each advance."""
    clock = TestClock(_START)
    assert clock() == _START
    clock.advance(_STEP)
    assert clock() == _START + _STEP


@pytest.mark.parametrize("step", [-1.0, math.nan, math.inf])
def test_the_clock_refuses_a_step_no_clock_takes(step: float) -> None:
    """Refuse a backwards, NaN or infinite step, naming the option."""
    with pytest.raises(ValueError, match=rf"^seconds= takes {_STEP_WANTED} \(got {step}\)$"):
        TestClock().advance(step)


async def test_the_clock_moves_only_as_told_and_hands_out_a_copy_of_its_sleeps() -> None:
    """Read ``now`` and ``epoch``, which nothing but ``advance`` and ``sleep`` move, and a fresh list of the sleeps.

    An assignment would move the clock backwards, or to no number, past the checks ``advance`` makes.
    """
    clock = TestClock(_START, epoch=1_000.0)
    await clock.sleep(_STEP)
    clock.sleeps.append(99.0)

    assert (clock.now, clock.epoch, clock.wall_clock(), clock.sleeps) == (
        _START + _STEP,
        1_000.0,
        1_000.0 + _START + _STEP,
        [_STEP],
    )
    assert clock.sleeps is not clock.sleeps
    for name in ("now", "epoch", "sleeps"):
        with pytest.raises(AttributeError):
            setattr(clock, name, 0.0)


async def test_a_sleep_advances_the_clock_and_is_recorded() -> None:
    """Advance by the slept seconds without waiting, and record them."""
    clock = TestClock()
    await clock.sleep(_STEP)
    assert (clock(), clock.sleeps) == (_STEP, [_STEP])


async def test_concurrent_sleeps_overlap_as_real_time_does() -> None:
    """Wake each sleeper at its own start plus its delay, earliest first: the clock ends at the latest, not the sum."""
    clock = TestClock(_START)
    woke: list[tuple[str, float]] = []

    async def nap(name: str, *seconds: float) -> None:
        for each in seconds:
            await clock.sleep(each)
            woke.append((name, clock() - _START))

    await asyncio.gather(nap("a", 10.0, 10.0), nap("b", 15.0), nap("c", 30.0), nap("d", 15.0))

    assert woke == [("a", 10.0), ("b", 15.0), ("d", 15.0), ("a", 20.0), ("c", 30.0)]
    assert clock() == _START + 30.0
    assert clock.sleeps == [10.0, 15.0, 30.0, 15.0, 10.0], "each wait is recorded as it begins"


async def test_a_cancelled_sleep_does_not_move_the_clock() -> None:
    """Leave the clock where it was when a sleep is cancelled before it wakes, as a real one would."""
    clock = TestClock()
    sleeper = asyncio.create_task(clock.sleep(60.0))
    await asyncio.sleep(0)
    sleeper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sleeper
    await clock.sleep(_STEP)
    assert (clock(), clock.sleeps) == (_STEP, [60.0, _STEP])


async def test_a_cancelled_sleep_never_moves_the_clock_however_long_the_loop_runs() -> None:
    """Leave the clock where it was through any number of quiet turns once the only sleep is cancelled."""
    clock = TestClock()
    sleeper = asyncio.create_task(clock.sleep(60.0))
    await asyncio.sleep(0)
    sleeper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sleeper
    for _ in range(_SETTLE_TURNS * 2):
        await asyncio.sleep(0)
    assert clock() == 0.0


async def _sleep_after_turns(clock: TestClock, turns: int, *, woken: bool) -> float:
    """Sleep 5 seconds *turns* turns of the loop after starting (after waking from a first sleep when *woken*).

    Another task sleeps 10 seconds from the start. Return the reading the 5-second sleep woke at.
    """
    other = asyncio.create_task(clock.sleep(10.0))
    if woken:
        await clock.sleep(1.0)
    else:
        await asyncio.sleep(0)
    for _ in range(turns):
        await asyncio.sleep(0)
    await clock.sleep(5.0)
    woke = clock()
    await other
    return woke


@pytest.mark.parametrize("woken", [False, True], ids=["after-a-sleep-begins", "after-a-wake"])
async def test_the_clock_moves_after_exactly_its_settling_turns(*, woken: bool) -> None:
    """Wait ``_SETTLE_TURNS`` quiet turns of the loop before moving: a sleep begun within them overlaps the other.

    The count starts again whenever a sleep begins or wakes. A sleep begun one turn later starts after the clock has
    moved to the other sleeper's wake.
    """
    started = 1.0 if woken else 0.0
    assert await _sleep_after_turns(TestClock(), _SETTLE_TURNS, woken=woken) == started + 5.0
    assert await _sleep_after_turns(TestClock(), _SETTLE_TURNS + 1, woken=woken) == 10.0 + 5.0


async def test_a_cancelled_sleep_due_with_another_is_left_asleep() -> None:
    """Wake the live sleeper and skip a cancelled one due at the same reading, which no one is waiting on."""
    clock = TestClock()
    live = asyncio.create_task(clock.sleep(_STEP))
    cancelled = asyncio.create_task(clock.sleep(_STEP))
    await asyncio.sleep(0)
    cancelled.cancel()
    await live
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert clock() == _STEP


@pytest.mark.parametrize("step", [-1.0, math.nan, math.inf])
async def test_a_sleep_refuses_a_step_no_clock_takes(step: float) -> None:
    """Refuse a backwards, NaN or infinite sleep, as :meth:`TestClock.advance` refuses the step, as its call reads."""
    with pytest.raises(ValueError, match=rf"^sleep\(seconds\) takes {_STEP_WANTED} \(got {step}\)$"):
        await TestClock().sleep(step)


async def test_a_sleep_refuses_a_step_that_is_no_number_as_its_call_reads() -> None:
    """Name the positional-only ``seconds`` as ``sleep(seconds)``, which a caller writes, not ``seconds=``."""
    with pytest.raises(TypeError, match=r"^sleep\(seconds\) takes seconds, a number \(got str\)$"):
        await TestClock().sleep(cast("Any", "1"))


async def test_concurrent_calls_back_off_together() -> None:
    """Retry two concurrent calls that each back off 30 s at t=30, inside their 45 s deadlines, as production would."""
    fake = FakeTransport().reply("GET", "/x", 503, 503, 200, 200)
    clock = TestClock(random=lambda: 1.0)
    with clock.install():
        client = Client(
            base_url="https://h.test",
            policy=CallPolicy(
                rate=Rate.per_second(1000), retry=RetryPolicy(attempts=2, backoff=Backoff(factor=15.0, max_wait=60.0))
            ),
            http=HttpOptions(transport=fake),
        )

    await asyncio.gather(client.get("x", expect=nothing, deadline=45.0), client.get("x", expect=nothing, deadline=45.0))

    assert clock.sleeps == [30.0, 30.0]
    assert clock() == pytest.approx(30.0)


async def test_a_client_built_under_install_waits_on_the_test_clock() -> None:
    """Sleep the retry backoff on the test clock: each wait recorded, and the clock moved by all of them."""
    fake = FakeTransport().reply("GET", "/x", 503, 503, 200)
    clock = TestClock(random=lambda: 1.0)
    with clock.install() as installed:
        assert installed is clock
        client = Client(
            base_url="https://h.test",
            policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(attempts=3, backoff=_EXACT_BACKOFF)),
            http=HttpOptions(transport=fake),
        )
    await client.get("x", expect=nothing)

    assert clock.sleeps == [2.0, 4.0]
    assert clock() == sum(clock.sleeps)


async def test_instant_waits_replaces_only_the_sleep() -> None:
    """Keep the clock in force, and replace the sleep with one that returns at once."""
    clock = TestClock()
    with clock.install(), instant_waits():
        timing = current_timing()
        assert timing.clock is clock
        await timing.sleep(_STEP)
    assert clock.sleeps == []


async def test_instant_waits_retries_without_waiting() -> None:
    """Retry a mocked failure as production does, sending every attempt."""
    fake = FakeTransport().reply("GET", "/x", httpx2.codes.SERVICE_UNAVAILABLE, httpx2.codes.OK)
    with instant_waits():
        client = Client(
            base_url="https://h.test", policy=CallPolicy(rate=Rate.per_second(1000)), http=HttpOptions(transport=fake)
        )
    await client.get("x", expect=nothing)
    assert len(fake.calls) == len(("503", "200"))


@pytest.mark.call_policy
async def test_instant_waits_makes_the_pacing_instant_too() -> None:
    """Make every wait return at once, a rate budget's pacing included, not only a retry's backoff."""
    clock = TestClock()
    fake = FakeTransport().reply("GET", "/x")
    with clock.install(), instant_waits():
        client = Client(
            base_url="https://h.test", policy=CallPolicy(rate=Rate.per_second(1)), http=HttpOptions(transport=fake)
        )
    for _ in range(3):
        await client.get("x", expect=nothing)

    assert (len(fake.calls), clock(), clock.sleeps) == (3, 0.0, [])


@pytest.mark.call_policy
@pytest.mark.parametrize("on_test_clock", [False, True], ids=["real-clock", "test-clock"])
async def test_instant_waits_sleeps_through_a_servers_pause_once(*, on_test_clock: bool) -> None:
    """Wait out a 429's pause in one instant sleep and send, on the real clock or a test clock nothing moves.

    The wait re-read a clock the sleep had not moved: it spun until the real clock passed the pause, and on a test
    clock it never ended.
    """
    fake = FakeTransport().reply("GET", "/x", Respond(429, retry_after=20.0), 200)
    recorder = Recorder()
    with TestClock().install() if on_test_clock else contextlib.nullcontext(), instant_waits():
        client = Client(base_url="https://h.test", http=HttpOptions(transport=fake), observers=[recorder])

    async with asyncio.timeout(5.0):
        await client.get("x", expect=nothing)

    assert [event.reason for event in recorder.of(RateLimited)] == ["pushback", "paused"]
    assert len(fake.calls) == len(("429", "200"))


def test_the_switch_is_named_for_every_wait() -> None:
    """Name it ``instant_waits``, since it makes pacing instant too: ``instant_retries`` is gone, with no alias."""
    assert "instant_retries" not in vars(headgate.testing)
    assert "instant_waits" in headgate.testing.__all__


@pytest.mark.call_policy
async def test_install_reaches_a_rate_budget_two_clients_share() -> None:
    """Pace two clients that share a budget built in the block on the test clock: their waits are its sleeps."""
    clock = TestClock()
    with clock.install():
        shared = RateBudget(Rate.per_second(1))
        clients = [
            Client(
                base_url="https://h.test",
                policy=CallPolicy(rate=shared),
                http=HttpOptions(transport=FakeTransport().reply("GET", "/x")),
            )
            for _ in range(2)
        ]

    for client in clients:
        await client.get("x", expect=nothing)

    assert clock.now == pytest.approx(1.0), "the second client waited its turn on the test clock"


#: A breaker that trips after one failure and cools down for 30 s.
_TRIP_AT_ONCE = BreakerPolicy(failure_threshold=1, recovery_timeout=30.0)


def test_install_reaches_the_cooldown_of_a_registry() -> None:
    """Run the cooldown of a breaker from a registry built in the block on the test clock."""
    clock = TestClock()
    with clock.install():
        registry = BreakerRegistry(_TRIP_AT_ONCE)
    _trip(registry)

    clock.advance(29.0)
    assert _breaker(registry).refusing
    clock.advance(1.0)
    assert not _breaker(registry).refusing


def test_what_is_built_outside_the_block_keeps_the_system_clock() -> None:
    """Leave a registry built before the block on the system clock: installing a clock changes nothing already built."""
    outside = BreakerRegistry(_TRIP_AT_ONCE)
    clock = TestClock()
    with clock.install():
        _trip(outside)
    clock.advance(30.0)

    assert _breaker(outside).refusing, "its cooldown runs in real time, which has not passed"


def _breaker(registry: BreakerRegistry) -> CircuitBreaker:
    """Return *registry*'s breaker for the test origin, which trips after one failure and cools down for 30 s."""
    return table_of(registry).breaker_for("https://h.test")


def _trip(registry: BreakerRegistry) -> None:
    """Open *registry*'s breaker for the test origin with one failure."""
    with _breaker(registry).track() as verdict:
        verdict.mark_failed()


@pytest.mark.parametrize(
    "build",
    [
        lambda: Backoff(**cast("Any", {"jitter": lambda: 1.0})),
        lambda: RateBudget(Rate.per_second(1), **cast("Any", {"wall_clock": time.time})),
        lambda: BreakerRegistry(**cast("Any", {"clock": time.monotonic})),
    ],
    ids=["backoff-jitter", "budget-wall-clock", "registry-clock"],
)
def test_the_old_clock_keywords_are_gone(build: Callable[[], object]) -> None:
    """Refuse ``jitter=``, ``wall_clock=`` and ``clock=``: each is a field of the one ``timing=`` now."""
    with pytest.raises(TypeError):
        build()


@pytest.mark.parametrize(
    "build",
    [
        lambda: RateBudget(Rate.per_second(1), **cast("Any", {"timing": Timing()})),
        lambda: RetryBudget(**cast("Any", {"timing": Timing()})),
        lambda: BreakerRegistry(**cast("Any", {"timing": Timing()})),
        lambda: CircuitBreaker(**cast("Any", {"timing": Timing()})),
        lambda: FaultyTransport(schedule=[], **cast("Any", {"sleep": asyncio.sleep})),
    ],
    ids=["rate-budget", "retry-budget", "registry", "breaker", "faulty-sleep"],
)
def test_no_constructor_takes_its_own_timing(build: Callable[[], object]) -> None:
    """Refuse ``timing=`` and ``FaultyTransport(sleep=)``: ``timing_override()`` and ``TestClock.install()`` are it."""
    with pytest.raises(TypeError):
        build()


async def test_a_faulty_transport_sleeps_on_the_clock_it_was_built_under() -> None:
    """Wait out a ``Slow`` step on the test clock installed when the fake network was built, after the block too."""
    clock = TestClock()
    with clock.install():
        network = FaultyTransport(schedule=[Slow(seconds=2.0)])
    async with httpx2.AsyncClient(transport=network) as client:
        await client.get("https://h.test/x")

    assert clock.now == pytest.approx(2.0)


def test_a_shared_registry_built_in_the_block_keeps_the_test_clock_after_it() -> None:
    """Trip and recover a breaker a shared registry builds after the block, on the clock installed when it was built."""
    clock = TestClock()
    with clock.install():
        shared = BreakerRegistry(_TRIP_AT_ONCE)
    _trip(shared)

    clock.advance(29.0)
    assert _breaker(shared).refusing
    clock.advance(1.0)
    assert not _breaker(shared).refusing


def test_the_timing_module_is_the_one_seam() -> None:
    """Export the same ``Timing`` the layers take, with all four seams."""
    assert headgate.timing.Timing is CoreTiming
    assert {field.name for field in dataclasses.fields(Timing)} == {"clock", "sleep", "wall_clock", "random"}


class _SyncSleep:
    """A sleep object whose ``__call__`` is not async."""

    def __call__(self, seconds: float, /) -> None:
        """Block for *seconds*."""
        time.sleep(seconds)


def _sleep_later(seconds: float, /) -> Awaitable[None]:
    """Return the coroutine ``asyncio.sleep`` makes, from a function that is not async."""
    return asyncio.sleep(seconds)


def _logged[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Wrap *function* in a plain one, as a logging decorator does with ``functools.wraps``, naming what it wraps."""

    @functools.wraps(function)
    def logged(*args: P.args, **kwargs: P.kwargs) -> R:
        return function(*args, **kwargs)

    return logged


def _wrapping_itself[F: Callable[..., object]](function: F) -> F:
    """Name *function* the wrapper of itself: a loop of ``__wrapped__``, which ``inspect.unwrap`` refuses."""
    functools.update_wrapper(function, function)
    return function


@_wrapping_itself
def _blocking_looped(seconds: float, /) -> None:
    """Block for *seconds*, its ``__wrapped__`` itself."""
    time.sleep(seconds)


def _yielding[**P, R](function: Callable[P, R]) -> Callable[P, Iterator[R]]:
    """Wrap *function* in a sync generator that yields what it returns, named after it with ``functools.wraps``."""

    @functools.wraps(function)
    def yielding(*args: P.args, **kwargs: P.kwargs) -> Iterator[R]:
        yield function(*args, **kwargs)

    return yielding


class _YieldingSleep:
    """A sleep object whose async ``__call__`` is behind a sync generator: calling it makes a generator."""

    @_yielding
    async def __call__(self, seconds: float, /) -> None:
        """Wait no time, were it ever awaited."""
        await asyncio.sleep(0 * seconds)


@pytest.mark.parametrize(
    ("sleep", "name"),
    [
        (time.sleep, "sleep"),
        (_SyncSleep(), "_SyncSleep"),
        (_sleep_later, "_sleep_later"),
        (_logged(time.sleep), "sleep"),
        (_blocking_looped, "_blocking_looped"),
        (_yielding(asyncio.sleep), "sleep"),
        (_YieldingSleep(), "_YieldingSleep"),
        (mock.call, "_Call"),
        (functools.cache(time.sleep), "sleep"),
    ],
    ids=[
        "time-sleep",
        "callable-object",
        "function-returning-a-coroutine",
        "decorated-sync-function",
        "wrapper-loop",
        "generator-wrapping-an-async-function",
        "object-whose-call-is-a-generator-wrapping-an-async-function",
        "attribute-for-anything",
        "cached-sync-function",
    ],
)
def test_a_sleep_that_is_not_async_is_refused_where_the_timing_is_built(sleep: object, name: str) -> None:
    """Refuse a sync sleep, naming it: ``time.sleep`` blocked the event loop at the first backoff, then failed."""
    message = (
        r"^sleep= takes an async function of seconds, such as asyncio\.sleep "
        rf"\(got {re.escape(name)}, which is not async\): a sync sleep would block the event loop at every wait$"
    )
    with pytest.raises(TypeError, match=message):
        Timing(sleep=cast("Any", sleep))


async def _async_reading() -> float:
    """Read nothing, as an async function, where a clock or a random draw goes."""
    return 0.0


class _AsyncReading:
    """A clock object whose ``__call__`` is async."""

    async def __call__(self) -> float:
        """Read nothing, as an async method."""
        return 0.0


@pytest.mark.parametrize(
    ("option", "wanted"),
    [
        ("clock", "a function returning monotonic seconds, such as time.monotonic"),
        ("wall_clock", "a function returning Unix seconds, such as time.time"),
        ("random", r"a function returning a draw in \[0, 1\), such as random.random"),
    ],
)
@pytest.mark.parametrize(
    ("reading", "name"), [(_async_reading, "_async_reading"), (_AsyncReading(), "_AsyncReading")], ids=["def", "object"]
)
def test_an_async_clock_or_random_source_is_refused_where_the_timing_is_built(
    option: str, wanted: str, reading: object, name: str
) -> None:
    """Refuse an async clock, wall clock or random source, which every layer reads without awaiting.

    Each was taken, and the first call failed far from it: ``unsupported operand type(s) for +: 'coroutine' and
    'float'``.
    """
    message = rf"^{option}= takes {wanted} \(got {name}, which is async\): it is read without awaiting, so write def$"
    with pytest.raises(TypeError, match=message):
        Timing(**cast("Any", {option: reading}))


def test_a_timing_copies_deep_copies_and_pickles_as_itself() -> None:
    """Copy, deep-copy and pickle the system's timing, its random draw included, which failed to.

    The draw was a bound method of a ``random.SystemRandom``, which raised ``NotImplementedError: System entropy source
    does not have state`` from both.
    """
    timing = Timing()
    copied = copy.deepcopy(timing)

    assert (copy.copy(timing), copied) == (timing, timing)
    assert hash(copied) == hash(timing)
    assert copied.sleep != asyncio.sleep
    assert b"Timing" in pickle.dumps(timing)


def test_the_default_seams_read_as_what_they_do() -> None:
    """Show each default by what it does, not by a private function's name no import reaches."""
    timing = Timing()

    assert (repr(timing.sleep), repr(timing.random)) == ("<asyncio.sleep>", "<random.SystemRandom().random>")
    assert repr(timing) == (
        "Timing(clock=<built-in function monotonic>, sleep=<asyncio.sleep>, wall_clock=<built-in function time>, "
        "random=<random.SystemRandom().random>)"
    )
    assert 0.0 <= timing.random() < 1.0


async def test_the_default_sleep_looks_up_asyncio_sleep_at_each_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sleep through ``asyncio.sleep`` as it is at the wait, so a process-wide patch of it applies."""
    waits: list[float] = []

    async def patched(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", patched)
    await Timing().sleep(2.5)

    assert waits == [2.5]


def test_a_test_clock_is_a_handle_its_copies_share() -> None:
    """Copy and deep-copy a clock as itself, and its timing onto it, and refuse to pickle it: it is a test's live time.

    A deep copy failed on its random draw, and a copy was another clock over the same sleepers.
    """
    clock = TestClock(_START)
    copied = copy.deepcopy(clock.timing)

    assert (copy.copy(clock), copy.deepcopy(clock)) == (clock, clock)
    assert copy.copy(clock) is clock
    assert copy.deepcopy(clock) is clock
    assert copied == clock.timing
    assert copied.clock is clock
    message = (
        r"^a TestClock is live state its clients share within one process, so it cannot be pickled: build one in each "
        r"process that uses it$"
    )
    with pytest.raises(TypeError, match=message):
        pickle.dumps(clock)


async def _waits_no_time(_self: object, seconds: float, /) -> None:
    """Wait no time, as a method of whatever it is set on."""
    await asyncio.sleep(0 * seconds)


class _CachedWaits:
    """Sleeps whose async function is behind ``functools.cache``: a method, and the object's own ``__call__``."""

    wait = functools.cache(_waits_no_time)
    __call__ = functools.cache(_waits_no_time)


def _awaited[**P, R](function: Callable[P, Awaitable[R]]) -> Callable[P, Coroutine[Any, Any, R]]:
    """Wrap *function* in an async one that awaits it, as an async tracing decorator does with ``functools.wraps``."""

    @functools.wraps(function)
    async def awaited(*args: P.args, **kwargs: P.kwargs) -> R:
        return await function(*args, **kwargs)

    return awaited


@pytest.mark.parametrize(
    ("sleep", "name", "cache"),
    [
        (functools.cache(asyncio.sleep), "sleep", "functools.cache"),
        (functools.lru_cache(maxsize=8)(asyncio.sleep), "sleep", "functools.lru_cache"),
        (functools.partial(functools.cache(asyncio.sleep)), "partial(sleep)", "functools.cache"),
        (_CachedWaits().wait, "_waits_no_time", "functools.cache"),
        (_CachedWaits(), "_CachedWaits", "functools.cache"),
        (_awaited(functools.cache(asyncio.sleep)), "sleep", "functools.cache"),
    ],
    ids=["cache", "lru-cache", "partial-of-a-cache", "cached-method", "object-whose-call-is-cached", "under-async"],
)
def test_an_async_sleep_behind_functools_cache_is_refused_where_the_timing_is_built(
    sleep: object, name: str, cache: str
) -> None:
    """Refuse an async sleep behind a functools cache anywhere among its layers, naming the cache and why.

    Each was taken, and a second wait of the same seconds raised ``cannot reuse already awaited coroutine``: the cache
    hands back the coroutine its first call made. One under an async decorator was taken here too, and an
    ``lru_cache`` was named ``functools.cache``.
    """
    message = (
        r"^sleep= takes an async function of seconds, such as asyncio\.sleep "
        rf"\(got {re.escape(name)}, behind {re.escape(cache)}\): {re.escape(cache)} caches the coroutine a call "
        r"makes, which can be awaited once$"
    )
    with pytest.raises(TypeError, match=message):
        Timing(sleep=cast("Any", sleep))


class _AsyncSleep:
    """A sleep object whose ``__call__`` is async, recording each wait."""

    def __init__(self) -> None:
        """Record nothing yet."""
        self.waits: list[float] = []

    async def __call__(self, seconds: float, /) -> None:
        """Record *seconds*, and wait no time."""
        self.waits.append(seconds)


async def _scaled(scale: float, seconds: float, /) -> None:
    """Wait *seconds* times *scale*: a sleep once *scale* is bound, as ``functools.partial`` binds it."""
    await asyncio.sleep(scale * seconds)


@_logged
async def _decorated(seconds: float, /) -> None:
    """Wait no time, behind a plain decorator: an async function whose wrapper is not one, but makes its coroutine."""
    await asyncio.sleep(0 * seconds)


class _DecoratedSleep:
    """A sleep object whose async ``__call__`` is behind a plain decorator."""

    @_logged
    async def __call__(self, seconds: float, /) -> None:
        """Wait no time."""
        await asyncio.sleep(0 * seconds)


class _Awaiting:
    """A decorator written as a class, whose async ``__call__`` awaits the method it holds, bound as methods are."""

    def __init__(self, method: Callable[..., Awaitable[None]]) -> None:
        """Hold *method*."""
        self._method = method

    def __get__(self, instance: object, owner: type | None = None) -> Callable[..., Coroutine[Any, Any, None]]:
        """Bind to *instance*, as a function does."""
        return self if instance is None else MethodType(self, instance)

    async def __call__(self, *args: object) -> None:
        """Await the method."""
        await self._method(*args)


class _ClassDecoratedWaits:
    """A sleep method behind a decorator written as a class: a method whose function is an async callable object."""

    @_Awaiting
    async def wait(self, seconds: float, /) -> None:
        """Wait no time."""
        await asyncio.sleep(0 * seconds)


async def test_an_async_sleep_of_any_shape_is_taken_and_awaited() -> None:
    """Take every shape that makes a coroutine, and wait through each.

    An async callable object, a partial of one or of an async function, an async function or ``__call__`` behind a
    plain decorator, whose ``functools.wraps`` wrapper names it, a partial of that, a method behind a decorator written
    as a class, whose ``__call__`` is async, and a test clock's sleep. A decorated one, and a partial of an async
    callable object, were refused, and a method behind a decorator class was refused until it was judged through it.
    """
    recorded = _AsyncSleep()
    clock = TestClock()
    partials = (functools.partial(recorded), functools.partial(_scaled, 0.0), functools.partial(_decorated))
    shapes = (recorded, *partials, _decorated, _DecoratedSleep(), _ClassDecoratedWaits().wait, clock.sleep)
    for sleep in (*shapes, asyncio.sleep):
        await Timing(sleep=sleep).sleep(1.0)
    with instant_waits():
        await current_timing().sleep(1.0)

    assert recorded.waits == [1.0, 1.0]
    assert clock.sleeps == [1.0]


def _in_a_thread[**P, R](function: Callable[P, R]) -> Callable[P, Coroutine[Any, Any, R]]:
    """Wrap a blocking *function* in an async one that runs it in a thread, naming it with ``functools.wraps``."""

    @functools.wraps(function)
    async def in_a_thread(*args: P.args, **kwargs: P.kwargs) -> R:
        return await asyncio.to_thread(function, *args, **kwargs)

    return in_a_thread


class _InAThread:
    """Run a blocking sleep in a thread, as asgiref's ``sync_to_async`` runs a function: named after it, async."""

    def __init__(self, sleep: Callable[[float], None]) -> None:
        """Run *sleep*, naming this after it."""
        self._sleep = sleep
        functools.update_wrapper(self, sleep)

    async def __call__(self, seconds: float, /) -> None:
        """Run the sleep for *seconds* in a thread."""
        await asyncio.to_thread(self._sleep, seconds)


@_wrapping_itself
async def _looped(seconds: float, /) -> None:
    """Wait no time, its ``__wrapped__`` itself."""
    await asyncio.sleep(0 * seconds)


async def test_an_async_wrapper_is_taken_as_it_is_whatever_it_wraps() -> None:
    """Take an async function or object that wraps a blocking sleep, and an async one that wraps itself, and await each.

    An async wrapper is judged as it is, before what it wraps: one that runs ``time.sleep`` in a thread is async, and so
    is a plain decorator stacked on it, judged by the wrapper it calls. Each was taken in 0.13.4.
    """
    for sleep in (_in_a_thread(time.sleep), _logged(_in_a_thread(time.sleep)), _InAThread(time.sleep), _looped):
        await Timing(sleep=sleep).sleep(0.0)


def test_a_retry_budget_built_in_the_block_slides_on_the_test_clock() -> None:
    """Measure a shared retry budget's window on the clock installed when it was built, read once then."""
    clock = TestClock()
    with clock.install():
        budget = RetryBudget(RetryShare(ratio=0.0, min_per_second=0.1, window=10.0))
    assert ledger_of(budget).try_spend()
    assert not ledger_of(budget).try_spend()

    clock.advance(20.0)
    assert ledger_of(budget).try_spend()


async def test_an_errors_retry_after_date_is_read_against_the_clients_wall_clock() -> None:
    """Give an error the wait a ``Retry-After`` HTTP-date asks for, measured from the test clock's epoch."""
    clock = TestClock()
    asked = email.utils.formatdate(clock.wall_clock() + 120, usegmt=True)
    fake = FakeTransport().reply("GET", "/x", httpx2.Response(503, headers={"Retry-After": asked}))
    with clock.install():
        client = Client(
            base_url="https://h.test",
            policy=CallPolicy(rate=Rate.per_second(1000), retry=RetryPolicy(max_retry_after=30.0), breaker=None),
            http=HttpOptions(transport=fake),
        )

    with pytest.raises(UpstreamStatusError) as raised:
        await client.get("x", expect=nothing)
    assert raised.value.retry_after == pytest.approx(120.0)


async def test_a_wait_the_server_asks_for_draws_no_random_number() -> None:
    """Draw from the timing's random source for a backoff only, so a seeded source replays whatever servers ask."""
    draws: list[None] = []

    def draw() -> float:
        draws.append(None)
        return 1.0

    clock = TestClock(random=draw)
    fake = FakeTransport().reply("GET", "/x", httpx2.Response(503, headers={"Retry-After": "1"}), 503, 200)
    with clock.install():
        client = Client(
            base_url="https://h.test",
            policy=CallPolicy(
                rate=Rate.per_second(1000), retry=RetryPolicy(attempts=3, backoff=_EXACT_BACKOFF), breaker=None
            ),
            http=HttpOptions(transport=fake),
        )

    await client.get("x", expect=nothing)
    assert len(draws) == 1, "the second retry backs off; the first waits the second the server asked"
    assert clock.sleeps == [1.0, 4.0]


#: Every shared object that holds time, built outside the block a test builds its client in.
type _Shared = tuple[RateBudget, BreakerRegistry, RetryBudget]


@pytest.mark.parametrize(
    ("policy", "what"),
    [
        (lambda shared: CallPolicy(rate=shared[0]), "RateBudget given as rate="),
        (lambda shared: CallPolicy(routes=(Route("/x", rate=shared[0]),)), "RateBudget given as rate="),
        (lambda shared: CallPolicy(breaker=shared[1]), "BreakerRegistry given as breaker="),
        (
            lambda shared: CallPolicy(retry=RetryPolicy(budget=shared[2])),
            "RetryBudget given as a RetryPolicy's budget=",
        ),
        (
            lambda shared: CallPolicy(routes=(Route("/x", retry=RetryPolicy(budget=shared[2])),)),
            "RetryBudget given as a RetryPolicy's budget=",
        ),
    ],
    ids=["rate", "route-rate", "breaker", "retry-budget", "route-retry-budget"],
)
def test_a_shared_object_on_another_timing_is_refused(policy: Callable[[_Shared], CallPolicy], what: str) -> None:
    """Refuse a client built on one timing given a budget or registry built on another, as a token auth is refused."""
    shared = (RateBudget(Rate.per_second(1)), BreakerRegistry(), RetryBudget())
    with TestClock().install(), pytest.raises(TypeError, match=rf"^the {what} runs on another timing than this client"):
        Client(base_url="https://h.test", policy=policy(shared))


def test_a_shared_object_on_the_clients_timing_is_taken() -> None:
    """Take a budget and a registry built in the block the client is built in."""
    clock = TestClock()
    with clock.install():
        shared, registry, retries = RateBudget(Rate.per_second(1)), BreakerRegistry(), RetryBudget()
        policy = CallPolicy(rate=shared, breaker=registry, retry=RetryPolicy(budget=retries))
        client = Client(base_url="https://h.test", policy=policy)
    assert budget_for(client) is shared


def test_a_client_built_with_its_policy_off_ignores_a_shared_object_on_another_timing() -> None:
    """Build a client under ``policy_disabled()`` whatever timing its shared objects run on: it uses neither."""
    shared, registry = RateBudget(Rate.per_second(1)), BreakerRegistry()
    with TestClock().install(), policy_disabled():
        client = Client(base_url="https://h.test", policy=CallPolicy(rate=shared, breaker=registry))
    assert budget_for(client) is not shared


def _deadline_client(clock: TestClock, reply: Callable[[httpx2.Request], Awaitable[httpx2.Response]]) -> Client:
    """Build, on *clock*, a client with a 5 s deadline and no retry, whose every GET is answered by *reply*."""
    with clock.install():
        return Client(
            base_url="https://h.test",
            policy=CallPolicy(rate=Rate.per_second(1000), deadline=5.0, retry=None),
            http=HttpOptions(transport=FakeTransport().reply("GET", "/x", reply)),
        )


async def test_a_calls_deadline_passes_on_the_test_clock() -> None:
    """Cut off a call whose fake takes 100 s of test time at its 5 s deadline, with the clock at 5 s.

    The deadline was kept by the event loop's own clock, so a fake that slept on the test clock outlasted it.
    """
    clock = TestClock()

    async def slow(_request: httpx2.Request) -> httpx2.Response:
        await clock.sleep(100.0)
        return httpx2.Response(200)

    client = _deadline_client(clock, slow)

    with pytest.raises(ClientTimeoutError, match=r"(?m)deadline exceeded after 5s$"):
        await client.get("x", expect=nothing)
    assert clock() == pytest.approx(5.0)


async def test_advancing_the_clock_past_a_deadline_cuts_the_call_off_at_once() -> None:
    """Cut off a call whose fake moves the clock past its deadline, then waits on what the clock does not move.

    The event loop's timer would cut it off too, but only the deadline's seconds later, in real time.
    """
    clock = TestClock()

    async def leaps(_request: httpx2.Request) -> httpx2.Response:
        clock.advance(10.0)
        return await asyncio.Future[httpx2.Response]()

    client = _deadline_client(clock, leaps)

    async with asyncio.timeout(1.0):
        with pytest.raises(ClientTimeoutError, match=r"(?m)deadline exceeded after 10s$"):
            await client.get("x", expect=nothing)


async def test_advancing_past_the_deadline_of_a_call_that_ended_moves_only_the_clock() -> None:
    """Pass the deadline of a call that has already answered without waking it: its wait ended with the call."""
    clock = TestClock()

    async def answers(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200)

    client = _deadline_client(clock, answers)
    await client.get("x", expect=nothing)

    clock.advance(10.0)

    assert clock() == pytest.approx(10.0)


async def test_a_deadline_the_event_loop_passed_is_left_alone_when_the_clock_reaches_it() -> None:
    """Leave a deadline the event loop's timer already passed alone when the clock reaches it as the block unwinds.

    The clock's wake rescheduled the timer it found expiring, which raised in the task that waits on the clock for the
    deadline, a task nobody awaits.
    """
    clock = TestClock()
    watches: list[asyncio.Task[Any]] = []

    async def unwinds_as_the_clock_passes() -> None:
        before = asyncio.all_tasks()
        async with keep_deadline(clock, clock() + 0.01):
            watches.extend(asyncio.all_tasks() - before)
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                clock.advance(1.0)
                await asyncio.sleep(0)
                raise

    with pytest.raises(TimeoutError):
        await unwinds_as_the_clock_passes()
    await asyncio.sleep(0)

    [watch] = watches
    assert watch.done()
    assert watch.cancelled() or watch.exception() is None


async def test_a_deadline_is_kept_on_the_test_clock_under_instant_waits() -> None:
    """Leave a deadline the test clock has not reached alone, though ``instant_waits`` makes every sleep return at once.

    The deadline waits on the clock, not on the sleep a client's waits take, so it neither fires at once nor shows up in
    :attr:`TestClock.sleeps`.
    """
    clock = TestClock()

    async def answers_in_a_second(_request: httpx2.Request) -> httpx2.Response:
        await clock.sleep(1.0)
        return httpx2.Response(200)

    with clock.install(), instant_waits():
        client = Client(
            base_url="https://h.test",
            policy=CallPolicy(rate=Rate.per_second(1000), deadline=5.0, retry=None),
            http=HttpOptions(transport=FakeTransport().reply("GET", "/x", answers_in_a_second)),
        )

    await client.get("x", expect=nothing)

    assert (clock(), clock.sleeps) == (pytest.approx(1.0), [1.0])
