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
from typing import Final, Protocol, cast, final, override

from headgate._core._kinds import callable_name, check_callable, check_kind, sealed

__all__ = [
    "SYSTEM_TIMING",
    "Clock",
    "Described",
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


@final
class Described[**P, R]:
    """A default function a signature and a ``repr`` show by what it does, ``<asyncio.sleep>``, not by a private name.

    It calls the function it wraps, ``__wrapped__``, which :func:`is_async` judges it by. Two that wrap one function
    under one description are equal, so a value holding one equals its copy, and itself rebuilt from a pickle.
    """

    __slots__ = ("__wrapped__", "_description")

    def __init__(self, function: Callable[P, R], description: str) -> None:
        """Wrap *function*, shown as ``<description>``."""
        self.__wrapped__ = function
        self._description = description

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Return what the wrapped function returns."""
        return self.__wrapped__(*args, **kwargs)

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Described):
            return NotImplemented
        return (self.__wrapped__, self._description) == (other.__wrapped__, other._description)

    @override
    def __hash__(self) -> int:
        return hash((self.__wrapped__, self._description))

    @override
    def __repr__(self) -> str:
        return f"<{self._description}>"


async def _asyncio_sleep(seconds: float, /) -> None:
    """Sleep through ``asyncio.sleep``, looked up on every call so a process-wide patch of it still applies."""
    await asyncio.sleep(seconds)


#: The default sleep: ``asyncio.sleep``, looked up on every call so a process-wide patch of it still applies.
asyncio_sleep: Final = Described(_asyncio_sleep, "asyncio.sleep")

#: The operating system's generator, not the ``random`` module's shared one: an application that seeds ``random`` (for
#: reproducible tests, say) would otherwise give every process it runs the same jitter, which exists to spread them.
_SYSTEM_RANDOM: Final = random.SystemRandom()


def _system_draw() -> float:
    """Return a draw in ``[0, 1)`` from the operating system's generator: a function, so a timing copies and pickles."""
    return _SYSTEM_RANDOM.random()


#: The default random source: the operating system's draw (see :data:`_SYSTEM_RANDOM`).
system_random: Final = Described(_system_draw, "random.SystemRandom().random")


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


def _cache_of(layer: object) -> tuple[Callable[..., object], str] | None:
    """Return what *layer* keeps the answers of, and its name, when it is a functools cache or a method of one."""
    cache = getattr(layer, "__func__", layer)
    if not isinstance(cache, _lru_cache_wrapper):
        return None
    # functools.cache is lru_cache(maxsize=None): nothing but the size tells the two apart.
    unbounded = cache.cache_parameters()["maxsize"] is None
    return cache.__wrapped__, "functools.cache" if unbounded else "functools.lru_cache"


def _judged(layer: object) -> bool | None:
    """Return whether *layer*, as it is, is async, or ``None`` for a plain layer, which is judged by what it calls."""
    if inspect.iscoroutinefunction(layer):
        return True
    if inspect.isgeneratorfunction(layer) or inspect.isasyncgenfunction(layer) or _cache_of(layer) is not None:
        return False
    return None


def _calls(function: Callable[..., object], *, unwrap: bool) -> Iterator[object]:
    """Yield each layer of *function* (:func:`layers_of`), each followed by the layers of what Python calls it through.

    That is its class's ``__call__``, and a method's function's: a plain function's is a slot wrapper, which decides
    nothing, while a decorator written as a class has one of its own, a coroutine function, say.
    """
    for layer in layers_of(function, unwrap=unwrap):
        yield layer
        called = layer.__func__ if inspect.ismethod(layer) else layer
        yield from layers_of(type(called).__call__, unwrap=unwrap)


def is_async(function: Callable[..., object], *, unwrap: bool) -> bool:
    """Return whether calling *function* makes a coroutine, which only awaiting runs: whether it, or what it calls, is.

    Each layer (:func:`layers_of`) is judged as it is, before what it wraps: a coroutine function, or a method of one,
    is async, whatever it wraps (an async wrapper that runs a blocking function in a thread, say); a generator function
    of either kind is not, whatever it wraps, nor is a ``functools.cache`` (or ``lru_cache``), which hands every equal
    call the coroutine the first one made. An object is called through its class's ``__call__``, which is what Python
    calls, and a method through its function's, a decorator written as a class included, and their layers are judged by
    the same rules. Only a layer that is none of these is judged by the next: a ``functools.partial``'s function, which
    it calls as it is, and with *unwrap* the function a plain wrapper calls, so a sleep or a resolver behind a logging
    decorator is the async function it decorates. Without, a plain wrapper is not async, since it may hand the
    coroutine to a task. A class is not, since calling it builds an instance, whatever its own ``__call__``.
    """
    deciding = next((layer for layer in _calls(function, unwrap=unwrap) if _judged(layer) is not None), None)
    return _judged(deciding) is True


def check_async(option: str, function: Callable[..., object], wanted: str, *, harm: str) -> None:
    """Refuse *function* for *option* unless calling it makes a coroutine (:func:`is_async`, unwrapped).

    :raises TypeError: naming *option*, what it takes (*wanted*) and *function*: an async function behind a
        ``functools.cache`` or ``lru_cache`` anywhere among its layers, an async decorator over it included, whose
        coroutine an equal call gets again, spent, or else a function that is not async, whose *harm* it says.
    """
    name = callable_name(function)
    for layer in _calls(function, unwrap=True):
        if (cache := _cache_of(layer)) is None:
            continue
        cached, kind = cache
        if is_async(cached, unwrap=True):
            msg = (
                f"{option}= takes {wanted} (got {name}, behind {kind}): {kind} caches the coroutine a call makes, "
                "which can be awaited once"
            )
            raise TypeError(msg)
    if not is_async(function, unwrap=True):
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

    :raises TypeError: for a field that cannot be called; a sleep that is not async, such as ``time.sleep``, which
        would block the event loop at the first wait and then fail, its result awaited, or that is behind a
        ``functools.cache``, which hands a second wait of the same seconds the coroutine the first one awaited; and a
        clock, wall clock or random source that is async, or an object whose ``__call__`` is, which every layer reads
        without awaiting.
    """

    clock: Clock = field(default=time.monotonic)
    sleep: Sleep = field(default=asyncio_sleep)
    wall_clock: Clock = field(default=time.time)
    random: RandomSource = field(default=system_random)

    def __post_init__(self) -> None:
        """Refuse a field that cannot be called, a sleep that is not async, and a reading that is."""
        sleep_wanted = "an async function of seconds, such as asyncio.sleep"
        check_callable("sleep", self.sleep, sleep_wanted)
        check_async("sleep", self.sleep, sleep_wanted, harm="a sync sleep would block the event loop at every wait")
        for option, reading, wanted in (
            ("clock", self.clock, "a function returning monotonic seconds, such as time.monotonic"),
            ("wall_clock", self.wall_clock, "a function returning Unix seconds, such as time.time"),
            ("random", self.random, "a function returning a draw in [0, 1), such as random.random"),
        ):
            check_callable(option, reading, wanted)
            # Not unwrapped, as an observer's notify is not: a plain wrapper may run what it wraps another way.
            if is_async(reading, unwrap=False):
                msg = (
                    f"{option}= takes {wanted} (got {callable_name(reading)}, which is async): it is read without "
                    "awaiting, so write def"
                )
                raise TypeError(msg)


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
