# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Time for tests: a clock that moves only when told to, and waits that return at once.

Both plug into :func:`headgate._core.timing_override`, which sets the clock and sleep of the clients constructed inside
a block, so they reach an SDK that fixes its client's options where it builds it.
"""

import asyncio
import heapq
import itertools
import math
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from typing import Final, NoReturn, Self, cast, final, override

from headgate._core import (
    RandomSource,
    Timing,
    check_callable,
    check_number,
    current_timing,
    option_text,
    refuse_pickle,
    sealed,
    system_random,
    timing_override,
)

__all__ = ["TestClock", "instant_waits"]

#: How many turns of the event loop pass with no sleep beginning or ending before the clock moves to the next wake:
#: room for the tasks that are not sleeping, and for those just woken, to run until they wait again.
_SETTLE_TURNS: Final = 16


@final
@sealed("drive it with advance(), and build under install()")
class TestClock:
    """A monotonic clock a test drives: it reads :attr:`now`, and its :meth:`sleep` advances it instead of waiting.

    Build under :meth:`install` and every duration measured by what the block builds is on this clock: a client's
    events, deadlines and retry budget, a token auth's lifetimes, a shared rate budget's pacing, a breaker registry's
    cooldowns. Every wait they make (retry backoff, pacing) moves it, so a test of time runs in no time.
    :attr:`sleeps` records each wait. The wall clock reads *epoch* plus the reading, so a ``Retry-After`` date and the
    monotonic clock agree, and *random* is the backoff's jitter draw (the system's by default; pass ``lambda: 1.0`` for
    the full, predictable backoff).

    Concurrent sleeps overlap, as they do in real time: each sleeper wakes at the reading it began at plus its delay.
    Once the event loop has turned a few times with no sleep beginning or ending, so that every task not sleeping has
    reached its next wait, the clock moves to the earliest wake. Two calls backing off 30 seconds together both retry
    at 30, not one at 30 and the other at 60.

    A clock is one test's live time, shared as a budget is: a copy or a deep copy of it, or of what holds it (its
    :attr:`timing`), is the clock itself, and pickling it raises ``TypeError``.
    """

    # Not a test class, whatever pytest's name-based collection thinks of "Test...".
    __test__ = False

    def __init__(
        self, start: float = 0.0, *, epoch: float = 1_800_000_000.0, random: RandomSource = system_random
    ) -> None:
        """Start the clock at *start*, its wall clock at *epoch* plus that, drawing jitter from *random*.

        :raises TypeError: for a *start* or *epoch* that is not a number, a ``bool`` included, and a *random* that
            cannot be called.
        """
        check_number("start", start, "seconds, a number")
        check_number("epoch", epoch, "Unix seconds, a number")
        check_callable("random", random, "a function returning a draw in [0, 1)")
        self._now = start
        self._epoch = epoch
        self._random = random
        self._sleeps: list[float] = []
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        # The deadlines waiting on the clock (_wake_at): woken once it reads theirs, but never a wake it moves to.
        self._deadlines: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()
        self._driven_on: asyncio.AbstractEventLoop | None = None
        self._quiet_turns = 0

    def __call__(self) -> float:
        """Return the current reading."""
        return self._now

    @property
    def now(self) -> float:
        """The current reading, which only :meth:`advance` and :meth:`sleep` move."""
        return self._now

    @property
    def epoch(self) -> float:
        """The Unix seconds the wall clock reads at a reading of 0."""
        return self._epoch

    @property
    def sleeps(self) -> list[float]:
        """Every wait :meth:`sleep` was asked for, in order, as a new list each time it is read."""
        return list(self._sleeps)

    def advance(self, seconds: float) -> None:
        """Move the clock forward by *seconds*; ``ValueError`` for a negative, NaN or infinite step, no clock's step.

        A call's deadline that the step reaches passes then.
        """
        _check_step("seconds", seconds)
        self._now += seconds
        self._wake_deadlines()

    async def sleep(self, seconds: float, /) -> None:
        """Record *seconds* and return once the clock reads *seconds* past now, moving it there if nothing wakes first.

        A sleep cancelled before it wakes leaves the clock where it was. ``ValueError`` for a step :meth:`advance`
        refuses.
        """
        _check_step("sleep(seconds)", seconds)
        self._sleeps.append(seconds)
        loop = asyncio.get_running_loop()
        wake = loop.create_future()
        heapq.heappush(self._sleepers, (self._now + seconds, next(self._order), wake))
        self._drive(loop)
        await wake

    def _wake_at(self, reading: float) -> asyncio.Future[None]:
        """Return a future done once the clock reads *reading*: a call's deadline waits on it.

        See :func:`~headgate._core.keep_deadline`. It is recorded as no sleep, and the clock never moves to it on its
        own: a sleep or :meth:`advance` that takes the clock there or past wakes it, at its reading, so a fake that
        sleeps past the deadline on this clock is cut off there, while a call that waits on anything else (a real
        server, a database) keeps the event loop's own timer, in real seconds.
        """
        loop = asyncio.get_running_loop()
        wake = cast("asyncio.Future[None]", loop.create_future())
        self._drop_ended_deadlines()
        heapq.heappush(self._deadlines, (reading, next(self._order), wake))
        return wake

    def _drop_ended_deadlines(self) -> None:
        """Drop the deadlines at the head whose calls ended, so the clock keeps no wait for a call that is gone."""
        deadlines = self._deadlines
        while deadlines and deadlines[0][2].done():
            heapq.heappop(deadlines)

    def _wake_deadlines(self) -> None:
        """Wake every deadline the clock has reached, and drop the ones whose calls ended or whose loop has closed."""
        deadlines = self._deadlines
        while deadlines and (deadlines[0][0] <= self._now or deadlines[0][2].done()):
            _, _, wake = heapq.heappop(deadlines)
            if not (wake.done() or wake.get_loop().is_closed()):
                wake.set_result(None)

    def _drive(self, loop: asyncio.AbstractEventLoop) -> None:
        """Restart the count of quiet turns, and keep the clock's turns going on *loop*."""
        self._quiet_turns = 0
        if self._driven_on is not loop:
            self._driven_on = loop
            loop.call_soon(self._turn, loop)

    def _turn(self, loop: asyncio.AbstractEventLoop) -> None:
        """Take one turn of *loop*: after enough quiet ones, move to the earliest wake and wake every sleeper due."""
        sleepers = self._sleepers
        while sleepers and (sleepers[0][2].done() or sleepers[0][2].get_loop() is not loop):
            heapq.heappop(sleepers)  # cancelled, or left behind by a loop that has closed
        if not sleepers:
            self._driven_on = None
            return
        if self._quiet_turns < _SETTLE_TURNS:
            self._quiet_turns += 1
        else:
            self._move_to(sleepers[0][0])
            self._quiet_turns = 0
        loop.call_soon(self._turn, loop)

    def _move_to(self, wake_at: float) -> None:
        """Move the clock to the earliest sleeper's *wake_at*, waking what is due, or to a deadline that comes first.

        A deadline before the wake stops the clock at the deadline's reading: the call it cuts off may take the sleeper
        with it, so the next quiet turn looks again.
        """
        self._drop_ended_deadlines()
        deadlines = self._deadlines
        if deadlines and deadlines[0][0] < wake_at:
            self._now = max(self._now, deadlines[0][0])
            self._wake_deadlines()
            return
        self._now = max(self._now, wake_at)
        sleepers = self._sleepers
        while sleepers and sleepers[0][0] <= self._now:
            _, _, wake = heapq.heappop(sleepers)
            if not wake.done():
                wake.set_result(None)
        self._wake_deadlines()

    def wall_clock(self) -> float:
        """Return Unix seconds: the *epoch* plus the current reading."""
        return self._epoch + self._now

    @property
    def timing(self) -> Timing:
        """This clock, its sleep, wall clock and random draw, as the :class:`~headgate.timing.Timing` they take."""
        return Timing(clock=self, sleep=self.sleep, wall_clock=self.wall_clock, random=self._random)

    @contextmanager
    def install(self) -> Generator[Self]:
        """Build everything constructed inside the block on this clock; yield it."""
        with timing_override(self.timing):
            yield self

    def __copy__(self) -> Self:
        """Return this clock itself: a copy of a test's time is that time, so its holders share it."""
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        """Return this clock itself, as :meth:`__copy__` does, so a deep copy of its timing keeps driving it."""
        del memo
        return self

    @override
    def __reduce__(self) -> NoReturn:
        """Refuse to be pickled: a clock is live state the clients built on it share, raising ``TypeError``."""
        refuse_pickle(self)


def _check_step(option: str, seconds: float) -> None:
    """Raise ``ValueError`` for a negative, NaN or infinite step, which no clock takes, and ``TypeError`` for no number.

    A ``bool`` is no number of seconds either. *option* names the step as the call reads: ``seconds`` for a keyword,
    ``sleep(seconds)`` for the positional-only parameter.
    """
    check_number(option, seconds, "seconds, a number")
    if not seconds >= 0 or math.isinf(seconds):
        wanted = "a finite number of seconds, 0 or more: a clock only moves forward"
        msg = f"{option_text(option)} takes {wanted} (got {seconds})"
        raise ValueError(msg)


async def _yield_once(_seconds: float, /) -> None:
    """Yield to the event loop once instead of sleeping, as a zero-second backoff would."""
    await asyncio.sleep(0)


@contextmanager
def instant_waits() -> Generator[None]:
    """Build the clients constructed inside the block with a sleep that returns at once, for every wait they make.

    A mocked failure is then retried exactly as production retries it, without waiting through the backoff, and a
    rate budget's pacing and the pauses a server asks for take no time either: a call sleeps through a pause once. The
    clock is left as it is, so this composes with :meth:`TestClock.install` (whose sleep it replaces), and a budget's
    ``pause_remaining`` still reads a pause the calls have slept through.
    """
    with timing_override(replace(current_timing(), sleep=_yield_once)):
        yield
