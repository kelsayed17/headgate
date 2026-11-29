# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Time and randomness as parameters: the clocks, the sleep and the random source every layer is handed.

Each layer that waits, measures or draws takes them as one :class:`Timing`, so a test drives time instead of waiting
for it, and pins a draw instead of hoping. The shapes are protocols over plain callables, so ``time.monotonic``,
``time.time``, ``asyncio.sleep`` and ``random.random`` satisfy them as they are.

A client (and the token auth it is given), and a shared budget or registry, read :func:`current_timing` when they are
built. An SDK usually fixes its client's options and exposes none of them, so a
test replaces the timing of everything it builds with :func:`timing_override` instead of reaching into each one.
"""

import asyncio
import functools
import inspect
import random
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

# What functools.cache and functools.lru_cache build, a type functools does not export.
from functools import _lru_cache_wrapper
from typing import Final, Protocol, cast, final

from headgate._core._kinds import callable_name, check_callable, check_kind, sealed

__all__ = [
    "SYSTEM_TIMING",
    "Clock",
    "RandomSource",
    "Sleep",
    "Timing",
    "asyncio_sleep",
    "check_async",
    "current_timing",
    "is_async",
    "keep_deadline",
    "system_random",
    "timing_override",
]

#: The method a clock that keeps time of its own (a ``TestClock``) has: ``wake_at(reading)`` returns a future done once
#: the clock reads *reading*, which a deadline on that clock waits on beside the event loop's timer; cancelling it drops
#: the wait.
WAKE_AT = "_wake_at"


class Clock(Protocol):
    """Return monotonic seconds: only differences between two readings mean anything."""

    def __call__(self) -> float:
        """Return the current reading."""
        ...


class Sleep(Protocol):
    """Wait *seconds* without blocking the event loop: an ``async def``, or an object whose ``__call__`` is one.

    The type takes any function that returns an awaitable, but ``Timing(sleep=)`` takes only one whose call makes a
    coroutine: a plain ``def`` that returns ``asyncio.sleep(seconds)`` raises ``TypeError``, so write it as an
    ``async def``.
    """

    def __call__(self, seconds: float, /) -> Awaitable[None]:
        """Return the coroutine that completes after *seconds*."""
        ...


class RandomSource(Protocol):
    """Return a uniform draw in ``[0, 1)``."""

    def __call__(self) -> float:
        """Return the next draw."""
        ...


async def asyncio_sleep(seconds: float, /) -> None:
    """Sleep through ``asyncio.sleep``, looked up on every call so a process-wide patch of it still applies."""
    await asyncio.sleep(seconds)


#: The operating system's generator, not the ``random`` module's shared one: an application that seeds ``random`` (for
#: reproducible tests, say) would otherwise give every process it runs the same jitter, which exists to spread them.
system_random: RandomSource = random.SystemRandom().random


#: How many layers of a callable :func:`layers_of` walks: a stack of decorators is a handful deep, and an object that
#: answers every attribute with another (``unittest.mock.call``) has no end.
_MOST_LAYERS: Final = 64


def layers_of(function: Callable[..., object], *, unwrap: bool = True) -> Iterator[Callable[..., object]]:
    """Yield *function*, then each callable it calls as it is, one at a time, outermost first.

    That is a ``functools.partial``'s function and, with *unwrap*, the function a wrapper that ``functools.wraps`` names
    after it wraps (``__wrapped__``), but not a class's, since calling a class builds an instance. The walk ends at a
    layer it met before, and after :data:`_MOST_LAYERS`.
    """
    held: dict[int, object] = {}  # each layer met, so that no id is reused while the walk runs
    layer: object = function
    while callable(layer) and id(layer) not in held and len(held) < _MOST_LAYERS:
        held[id(layer)] = layer
        yield layer
        if isinstance(layer, functools.partial):
            layer = layer.func
        elif unwrap and not isinstance(layer, type):
            layer = getattr(layer, "__wrapped__", None)
        else:
            return


def _cached(layer: object) -> Callable[..., object] | None:
    """Return the function *layer* keeps the answers of, when it is a ``functools.cache`` or a method of one."""
    cache = getattr(layer, "__func__", layer)
    return cache.__wrapped__ if isinstance(cache, _lru_cache_wrapper) else None


def _judged(layer: object) -> bool | None:
    """Return whether *layer*, as it is, is async, or ``None`` for a plain layer, which is judged by what it calls."""
    if inspect.iscoroutinefunction(layer):
        return True
    if inspect.isgeneratorfunction(layer) or inspect.isasyncgenfunction(layer) or _cached(layer) is not None:
        return False
    return None


def _deciding(function: Callable[..., object], *, unwrap: bool) -> object:
    """Return the first layer of *function* that is not plain (:func:`is_async`), or ``None`` when none is."""
    for layer in layers_of(function, unwrap=unwrap):
        if _judged(layer) is not None:
            return layer
        if not inspect.isroutine(layer):
            # Python calls an object through its class's __call__, whose layers are judged as the object's are.
            for call in layers_of(type(layer).__call__, unwrap=unwrap):
                if _judged(call) is not None:
                    return call
    return None


def is_async(function: Callable[..., object], *, unwrap: bool) -> bool:
    """Return whether calling *function* makes a coroutine, which only awaiting runs: whether it, or what it calls, is.

    Each layer (:func:`layers_of`) is judged as it is, before what it wraps: a coroutine function, or a method of one,
    is async, whatever it wraps (an async wrapper that runs a blocking function in a thread, say); a generator function
    of either kind is not, whatever it wraps, nor is a ``functools.cache`` (or ``lru_cache``), which hands every equal
    call the coroutine the first one made. An object is called through its class's ``__call__``, which is what Python
    calls, and its layers are judged by the same rules. Only a layer that is none of these is judged by the next: a
    ``functools.partial``'s function, which it calls as it is, and with *unwrap* the function a plain wrapper calls,
    so a sleep or a resolver behind a logging decorator is the async function it decorates. Without, a plain wrapper is
    not async, since it may hand the coroutine to a task. A class is not, since calling it builds an instance, whatever
    its own ``__call__``.
    """
    return _judged(_deciding(function, unwrap=unwrap)) is True


def check_async(option: str, function: Callable[..., object], wanted: str, *, harm: str) -> None:
    """Refuse *function* for *option* unless calling it makes a coroutine (:func:`is_async`, unwrapped).

    :raises TypeError: naming *option*, what it takes (*wanted*) and *function*: an async function behind a
        ``functools.cache``, whose coroutine an equal call gets again, spent, or else a function that is not async,
        whose *harm* it says.
    """
    layer = _deciding(function, unwrap=True)
    if _judged(layer) is True:
        return
    name = callable_name(function)
    cached = _cached(layer)
    if cached is not None and is_async(cached, unwrap=True):
        msg = (
            f"{option}= takes {wanted} (got {name}, behind functools.cache): functools.cache caches the coroutine a "
            "call makes, which can be awaited once"
        )
    else:
        msg = f"{option}= takes {wanted} (got {name}, which is not async): {harm}"
    raise TypeError(msg)


@final
@sealed("build a Timing of the clock, sleep, wall_clock and random you need")
@dataclass(frozen=True, slots=True, kw_only=True)
class Timing:
    """The clocks, the sleep and the random source a client, a token auth, a budget or a registry runs on.

    * ``clock``: monotonic seconds, which every duration is measured on: deadlines, pacing, cooldowns, token lifetimes.
    * ``sleep``: how a wait is waited: an async function, or an object whose ``__call__`` is one, as it is, in a
      ``functools.partial``, or behind a plain decorator whose ``functools.wraps`` wrapper names it.
    * ``wall_clock``: Unix seconds, which a ``Retry-After`` date and a ``RateLimit`` epoch are read against.
    * ``random``: the draw a backoff's jitter is made from.

    :raises TypeError: for a field that cannot be called, and a sleep that is not async, such as ``time.sleep``, which
        would block the event loop at the first wait and then fail, its result awaited, or that is behind a
        ``functools.cache``, which hands a second wait of the same seconds the coroutine the first one awaited.
    """

    clock: Clock = field(default=time.monotonic)
    sleep: Sleep = field(default=asyncio_sleep)
    wall_clock: Clock = field(default=time.time)
    random: RandomSource = field(default=system_random)

    def __post_init__(self) -> None:
        """Refuse a clock, a sleep or a random source that cannot be called, and a sleep that is not async."""
        check_callable("clock", self.clock, "a function returning monotonic seconds, such as time.monotonic")
        sleep_wanted = "an async function of seconds, such as asyncio.sleep"
        check_callable("sleep", self.sleep, sleep_wanted)
        check_async("sleep", self.sleep, sleep_wanted, harm="a sync sleep would block the event loop at every wait")
        check_callable("wall_clock", self.wall_clock, "a function returning Unix seconds, such as time.time")
        check_callable("random", self.random, "a function returning a draw in [0, 1), such as random.random")


#: Production timing: ``time.monotonic``, ``asyncio.sleep``, ``time.time`` and the operating system's random draw.
SYSTEM_TIMING = Timing()

#: The timing clients built in this context take. A ``ContextVar`` so concurrent tasks cannot see each other's override.
_TIMING: ContextVar[Timing] = ContextVar("headgate_timing", default=SYSTEM_TIMING)


def current_timing() -> Timing:
    """Return the timing an object built right now takes."""
    return _TIMING.get()


@contextmanager
def timing_override(timing: Timing) -> Generator[None]:
    """Build with *timing*, not the system's (``Timing()``), everything constructed inside the block with none given.

    :raises TypeError: for a *timing* that is not a :class:`Timing`, when the block is entered.
    """
    check_kind("timing", timing, Timing, "a Timing, such as TestClock().timing")
    token = _TIMING.set(timing)
    try:
        yield
    finally:
        _TIMING.reset(token)


@asynccontextmanager
async def keep_deadline(clock: Clock, deadline: float | None) -> AsyncGenerator[asyncio.Timeout]:
    """Cancel the block once *deadline*, a reading of *clock*, passes, raising ``TimeoutError`` as ``asyncio.timeout``.

    Yield the running ``asyncio.Timeout``, whose ``expired()`` says whether the deadline cut the block off; a *deadline*
    of ``None`` never does. The event loop keeps the deadline after the seconds left, as it keeps time on
    ``time.monotonic``. A clock that keeps time of its own (a ``TestClock``, :data:`WAKE_AT`) also passes the deadline
    once it reads it, so a fake that sleeps past the deadline on that clock is cut off at the deadline's reading.
    """
    wake_at = cast("Callable[[float], asyncio.Future[None]] | None", getattr(clock, WAKE_AT, None))
    async with asyncio.timeout(None if deadline is None else deadline - clock()) as timer:
        if deadline is None or wake_at is None:
            yield timer
            return
        loop = asyncio.get_running_loop()
        # Registered now, before the block runs, so a step the block makes past the deadline wakes it.
        wake = wake_at(deadline)

        async def expire() -> None:
            await wake
            # The event loop's timer may have passed the deadline first, the block still unwinding.
            if not timer.expired():
                timer.reschedule(loop.time())

        watch = loop.create_task(expire())
        try:
            yield timer
        finally:
            # The wake too, which the watch may not have reached: the clock drops a wake once it is done.
            wake.cancel()
            watch.cancel()
