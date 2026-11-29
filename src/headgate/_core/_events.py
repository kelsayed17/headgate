# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Typed events: what a client reports about its calls, instead of logging.

Every event is a frozen value carrying sanitized data only: a URL with its credentials redacted, a method, the route
template, statuses, exception type names and durations on the client's clock. No header, body or credential is ever
put in one. :mod:`headgate.events` is the public face of this module.

An :class:`Observer` installed through the client's ``observers=...`` receives them. Observers run inline, in the order
they were given, so one should hand slow work to a queue. An exception an observer raises never reaches the call: the
:class:`Emitter` swallows it and counts it in :data:`OBSERVER_FAILURES`, which ``headgate.health.observer_failures``
reads.

The event set is defined here, below the policy subpackages, so that every layer can emit the events it owns through
the call's :class:`~headgate._core.CallContext`.
"""

import contextlib
import itertools
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, final

from headgate._core._kinds import sealed

__all__ = [
    "OBSERVER_FAILURES",
    "SILENT",
    "AttemptFinished",
    "BreakerChanged",
    "BreakerState",
    "CacheChecked",
    "CacheOutcome",
    "CallEvent",
    "CallFinished",
    "CallInfo",
    "CallStarted",
    "DeprecationNoticed",
    "Emitter",
    "Event",
    "Observer",
    "RateLimited",
    "RetryScheduled",
]

#: Process-unique call ids, so an observer can group the events of one call among many concurrent ones.
_CALL_IDS = itertools.count(1)


@final
@sealed("read the CallInfo an event carries")
@dataclass(frozen=True, slots=True, kw_only=True)
class CallInfo:
    """What identifies one logical call in every event about it.

    ``url`` is the URL the call was given, sanitized and bounded; ``template`` is the t-string template the URL was
    rendered from (``"series/{series_id}"``), OpenTelemetry's ``url.template``, or ``None`` for a literal string or an
    ``httpx2.URL``. ``full_url`` is the absolute URL of the request as first built (before any redirect), sanitized:
    what an observer needs to name the server, as an OpenTelemetry span does, and a middleware to read where its call
    goes. Every call has one.
    """

    method: str
    url: str
    full_url: str
    template: str | None = None
    call_id: int = field(default_factory=lambda: next(_CALL_IDS))


class BreakerState(StrEnum):
    """Circuit-breaker states; the value is what a breaker reports."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CacheOutcome(StrEnum):
    """What the HTTP cache did for one request.

    * ``HIT``: a stored response answered it;
    * ``MISS``: it went to the network (and its response may have been stored);
    * ``COALESCED``: it waited on an identical request's download and got a copy of its response, or its failure;
    * ``DEGRADED``: the storage failed when the request was looked up, so it went to the network uncached;
    * ``UNSTORED``: the call accepted the network's answer, but it could not be stored: the storage failed while
      writing it, or the write outlasted the call's deadline. Reported after the call's ``MISS``, or its ``COALESCED``
      when it waited on the download and was the first to accept it, since an entry is written once.

    The cache is TTL-only and never revalidates an entry with the origin, so there is no revalidated outcome.
    """

    HIT = "hit"
    MISS = "miss"
    COALESCED = "coalesced"
    DEGRADED = "degraded"
    UNSTORED = "unstored"


@dataclass(frozen=True, slots=True, kw_only=True)
class CallEvent:
    """Base of every event about one call: :attr:`call` names it."""

    call: CallInfo


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class CallStarted(CallEvent):
    """A call's request was built and is about to be sent."""


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptFinished(CallEvent):
    """One send of the call finished: a response head arrived (``status_code``) or it raised (``error``, a type name).

    ``attempt`` counts from 1 across the call's sends, retries and followed redirects included; ``elapsed`` is the
    send's duration in seconds on the client's clock.
    """

    attempt: int
    status_code: int | None = None
    error: str | None = None
    elapsed: float


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class RetryScheduled(CallEvent):
    """The retry layer will send the call again after ``delay`` seconds, because of ``reason``."""

    attempt: int
    delay: float
    reason: str


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class RateLimited(CallEvent):
    """The call's rate budget held it back, or its response paused the budget, for ``delay`` seconds.

    ``reason`` says which: ``"paced"`` or ``"throttled"``, the call waited for its turn at the configured rate or at
    the rate adaptive throttling lowered it to; ``"paused"``, it waited out a pause the server asked for; and
    ``"pushback"``, its own response asked for that pause, which every call sharing the budget then waits out.
    """

    delay: float
    reason: str


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class CacheChecked(CallEvent):
    """The HTTP cache checked the call, or could not store its answer: ``outcome`` says which, and what it did."""

    outcome: CacheOutcome


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class DeprecationNoticed(CallEvent):
    """The call's response announced that its endpoint is deprecated (RFC 9745) or will be sunset (RFC 8594).

    * ``deprecated``: the response carried a valid ``Deprecation`` header;
    * ``deprecated_at``: the date it names (in the past: deprecated since then; in the future: deprecated from then),
      or ``None`` for the older ``Deprecation: true`` and for a response with only a ``Sunset`` header;
    * ``sunset_at``: the ``Sunset`` date, after which the endpoint may stop answering, or ``None``;
    * ``link`` / ``sunset_link``: the ``Link`` targets with ``rel="deprecation"`` / ``rel="sunset"`` (where the
      provider documents the change), resolved against the request URL and with credentials redacted.
    """

    deprecated: bool = False
    deprecated_at: datetime | None = None
    sunset_at: datetime | None = None
    link: str | None = None
    sunset_link: str | None = None


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class CallFinished(CallEvent):
    """A call ended: with the final ``status_code``, or raising ``error`` (the ``ClientError`` type name).

    ``attempts`` is how many sends it made; ``elapsed`` its whole duration in seconds on the client's clock.
    """

    status_code: int | None = None
    error: str | None = None
    attempts: int
    elapsed: float


@final
@sealed("headgate sends its events, and an observer reads them by their fields")
@dataclass(frozen=True, slots=True, kw_only=True)
class BreakerChanged:
    """An origin's circuit breaker moved from ``previous`` to ``state``; ``call`` is the call that moved it, if any."""

    origin: str
    previous: BreakerState
    state: BreakerState
    failures: int
    call: CallInfo | None = None


type Event = (
    CallStarted
    | AttemptFinished
    | RetryScheduled
    | RateLimited
    | BreakerChanged
    | CacheChecked
    | DeprecationNoticed
    | CallFinished
)
"""Every event a client emits."""


class Observer(Protocol):
    """Receives a client's events. Installed with the client's ``observers=(...)``."""

    def notify(self, event: Event) -> None:
        """Handle *event*; any exception raised here is counted and swallowed, never raised into the call."""
        ...


#: How many times each observer class raised from ``notify``, or returned a coroutine nothing would await, since process
#: start, keyed by its module and qualified name (``"myapp.metrics.Exporter"``), so two classes of one name in
#: different modules are counted apart.
#: Unbounded, since its keys are observer classes, which a program defines a fixed few of, not hosts it is handed.
OBSERVER_FAILURES: Counter[str] = Counter()


class Emitter:
    """Deliver events to a client's observers, isolating the call from any observer's failure."""

    __slots__ = ("_observers",)

    def __init__(self, observers: tuple[Observer, ...] = ()) -> None:
        """Deliver to *observers*, in order."""
        self._observers = observers

    @property
    def active(self) -> bool:
        """Whether anyone is listening, so a hot path can skip building an event nobody receives."""
        return bool(self._observers)

    def emit(self, event: Event) -> None:
        """Hand *event* to every observer; one that raises is counted in :data:`OBSERVER_FAILURES` and skipped.

        So is one whose plain ``notify`` returns a coroutine (``lambda event: queue.put(event)``), which nothing would
        await: it is closed unrun, so Python does not warn that it was never awaited, and the count is its record.
        """
        for observer in self._observers:
            delivered = False
            # An observer is the caller's code, outside headgate's error contract: whatever it raises must not
            # change the call's outcome, and headgate never logs, so the count is the whole record.
            with contextlib.suppress(Exception):
                returned: object = observer.notify(event)
                # None first: what nearly every notify returns, and an ABC's isinstance costs about 100 ns a call.
                if returned is not None and isinstance(returned, Coroutine):
                    returned.close()
                else:
                    delivered = True
            if not delivered:
                kind = type(observer)
                OBSERVER_FAILURES[f"{kind.__module__}.{kind.__qualname__}"] += 1


#: The emitter of a client with no observers.
SILENT = Emitter()
