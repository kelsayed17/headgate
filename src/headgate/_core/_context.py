# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The per-call context: what every layer of the stack knows about the logical call a request belongs to.

``Client`` builds one :class:`CallContext` per call and stamps it on the request in a single extension.
httpx2 hands a request's extensions to every redirect hop, and the cache layer restores them below hishel, so every
layer from the auth flow down to the network transport finds the same object with :meth:`CallContext.find`. Layers
read and write it through its methods, never through extension keys of their own:

* what the call is: :attr:`~CallContext.info` (method, sanitized URL, template, call id);
* when it must end: :attr:`~CallContext.deadline`, absolute on the client's clock, :meth:`~CallContext.remaining`,
  and :meth:`~CallContext.fit_timeouts`, which cuts a request's timeouts to it;
* its sends: :meth:`~CallContext.begin_attempt`, :attr:`~CallContext.attempt` and the current attempt's
  :attr:`~CallContext.progress` (whether a connection was obtained and how many request bytes were written);
* what it carries: :attr:`~CallContext.idempotency_key` and whether its redirects are followed;
* what happened: :meth:`~CallContext.add_note` lines, which the client adds to the error it raises, and
  :meth:`~CallContext.emit` for events;
* per-layer data: a layer that needs a value of its own on the call declares a typed :class:`Slot` in its own module and
  reads and writes it with :meth:`~CallContext.get` and :meth:`~CallContext.put`.
"""

import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final, cast, final, override

import httpx2

from headgate._core._events import SILENT, CallInfo, Emitter, Event
from headgate._core._kinds import sealed
from headgate._core._time import Clock

__all__ = ["SENDING", "CallContext", "CallView", "SendProgress", "Slot", "call_view", "progress_of"]

#: The one request extension headgate keeps its per-call state in.
_EXTENSION: Final = "headgate.call"
#: The extension holding a request's requested phase limits, including explicit overrides since a previous fit.
_REQUESTED_TIMEOUT: Final = "headgate.requested_timeout"
#: The last fitted phase values, copied so an in-place middleware override remains detectable.
_FITTED_TIMEOUT: Final = "headgate.fitted_timeout"


#: A request's httpx2 timeouts as ``(phase, seconds)`` pairs sorted by phase; ``None`` is a phase without a limit.
type PhaseTimeouts = tuple[tuple[str, float | None], ...]


def _phases(timeout: object) -> dict[str, float | None]:
    """Return *timeout*, a request's ``timeout`` extension, as limits by phase; empty when it is not one."""
    if not isinstance(timeout, dict):
        return {}
    return {str(phase): limit for phase, limit in timeout.items()}


def _requested(request: httpx2.Request) -> dict[str, float | None]:
    """Return the limits by phase *request* asked for, as :meth:`CallContext.requested_timeouts` describes."""
    extensions = request.extensions
    original = _phases(extensions.get(_REQUESTED_TIMEOUT))
    fitted = _phases(extensions.get(_FITTED_TIMEOUT))
    return {
        phase: original.get(phase, limit) if phase in fitted and limit == fitted[phase] else limit
        for phase, limit in _phases(extensions.get("timeout")).items()
    }


@dataclass(slots=True)
class SendProgress:
    """What one attempt established about sending: whether it was handed to the network, connected, and bytes written.

    These are facts, recorded by whichever layer can observe them, so the retry layer can tell a request that never
    left from one that may have been processed.
    """

    dispatched: bool = False
    connected: bool = False
    bytes_sent: int = 0
    #: What the call's deadline had left when the attempt was handed to the network (``None``: not yet, or no deadline).
    left_at_dispatch: float | None = None
    #: Whether a 429 answered the attempt: the origin's pushback, whose time is not the origin's failing.
    throttled: bool = False

    def mark_dispatched(self, left: float | None = None) -> None:
        """Record that the attempt was handed to the network transport, past the rate budget, middleware and signer.

        *left* is what the call's deadline had left then.
        """
        self.dispatched = True
        self.left_at_dispatch = left

    def mark_throttled(self) -> None:
        """Record that a 429 answered the attempt."""
        self.throttled = True

    def mark_connected(self) -> None:
        """Record that the attempt obtained a connection."""
        self.connected = True

    def add_sent(self, count: int) -> None:
        """Record that *count* more request bytes were written."""
        self.bytes_sent += count


class Slot[T]:
    """A typed key for a value one layer keeps on a :class:`CallContext`; compared by identity."""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        """Name the slot, for its ``repr`` only."""
        self.name = name

    @override
    def __repr__(self) -> str:
        """Return ``Slot('name')``."""
        return f"Slot({self.name!r})"


class CallContext:
    """One logical call's state, shared by every layer that handles one of its requests. See the module docstring."""

    __slots__ = (
        "_attempt",
        "_clock",
        "_deadline",
        "_earlier",
        "_emitter",
        "_notes",
        "_progress",
        "_sent",
        "_slots",
        "follow_redirects",
        "idempotency_key",
        "info",
        "started_at",
    )

    def __init__(
        self,
        info: CallInfo,
        *,
        clock: Clock = time.monotonic,
        deadline_after: float | None = None,
        emitter: Emitter = SILENT,
    ) -> None:
        """Start the call *info* now on *clock*, due *deadline_after* seconds from now (``None``: no deadline)."""
        self.info = info
        self._clock = clock
        self.started_at = clock()
        self._deadline = None if deadline_after is None else self.started_at + deadline_after
        self._emitter = emitter
        self._attempt = 0
        self._progress = SendProgress()
        # The progress of each attempt begun before the current one, so a withdrawn attempt gives the call its own back.
        self._earlier: list[SendProgress] = []
        self._sent = False
        self._notes: list[str] = []
        self._slots: dict[object, object] = {}
        #: The ``Idempotency-Key`` (or configured header) value every attempt of the call carries, if any.
        self.idempotency_key: str | None = None
        #: Whether httpx2 follows this call's redirects, read by the hook that drops a followed redirect's body.
        self.follow_redirects = True

    # Finding the context of a request.

    def attach(self, request: httpx2.Request) -> None:
        """Stamp this context on *request*."""
        request.extensions[_EXTENSION] = self

    @staticmethod
    def find(request: httpx2.Request) -> CallContext | None:
        """Return the context stamped on *request*, or ``None`` for a request no client call built."""
        found = request.extensions.get(_EXTENSION)
        return found if isinstance(found, CallContext) else None

    @staticmethod
    def of(request: httpx2.Request) -> CallContext:
        """Return the context stamped on *request*, stamping a standalone one first when it has none.

        A request a layer is handed directly (a test driving one transport, a hop an auth flow built) has no client
        call around it; its standalone context names the request's origin and path only, and has no deadline.
        """
        found = CallContext.find(request)
        if found is not None:
            return found
        bare = request.url.copy_with(query=None, fragment=None, userinfo=b"")
        context = CallContext(CallInfo(method=request.method, url=str(bare), full_url=str(bare)))
        context.attach(request)
        return context

    # Time.

    @property
    def clock(self) -> Clock:
        """The clock the deadline and every duration of this call are measured on."""
        return self._clock

    @property
    def deadline(self) -> float | None:
        """The clock reading by which the call must end, or ``None`` when it has no deadline."""
        return self._deadline

    def remaining(self) -> float | None:
        """Return the seconds left before the deadline (negative once past it), or ``None`` without a deadline."""
        return None if self._deadline is None else self._deadline - self._clock()

    @property
    def earliest_send_left(self) -> float | None:
        """The most the deadline had left when one of the call's attempts went to the network, of those no 429 answered.

        ``None`` before any did, or without a deadline. The wait a 429 asks for is the client's, so the send after it is
        judged on its own; an attempt still on the network, a hedge's included, keeps its own reading.
        """
        lefts = [
            progress.left_at_dispatch
            for progress in (*self._earlier, self._progress)
            if progress.left_at_dispatch is not None and not progress.throttled
        ]
        return max(lefts, default=None)

    def elapsed(self) -> float:
        """Return the seconds since the call started."""
        return self._clock() - self.started_at

    def fit_timeouts(self, request: httpx2.Request, *, floor: float = 0.0) -> None:
        """Cut *request*'s httpx2 timeouts to the time left before the deadline, never below *floor* seconds.

        Each phase keeps its own limit when that is shorter; a phase with no limit gets the time left. A call without a
        deadline, or a request without a ``timeout`` extension, is left as it is. Every layer that waits before a send
        calls it, so the send that follows cannot outlast the call. httpx2 starts each phase's clock only when that
        phase begins, so near the deadline it is the call's own deadline timer that ends the send, not these.
        """
        remaining = self.remaining()
        timeout = request.extensions.get("timeout")
        if remaining is None or not isinstance(timeout, dict):
            return
        # Recorded on the request itself: a call's hops (a token mint, say) may ask for timeouts of their own.
        request.extensions[_REQUESTED_TIMEOUT] = _requested(request)
        left = max(remaining, floor)
        request.extensions["timeout"] = {
            phase: left if limit is None else min(limit, left) for phase, limit in timeout.items()
        }
        request.extensions[_FITTED_TIMEOUT] = dict(request.extensions["timeout"])

    @staticmethod
    def requested_timeouts(request: httpx2.Request) -> PhaseTimeouts:
        """Return the httpx2 timeouts *request* asked for, before :meth:`fit_timeouts` cut any of them to a deadline.

        Before any fit, they are its own ``timeout`` extension (none without one). A phase explicitly changed since
        the last fit is a new requested limit, including a middleware override on a later retry. An override equal to
        the last fitted value is treated as unchanged.
        """
        # Sorted by phase, which is unique, so the limits (a float or None) are never compared.
        return tuple(sorted(_requested(request).items()))

    @staticmethod
    def timeouts_cut(request: httpx2.Request) -> bool:
        """Return whether :meth:`fit_timeouts` cut *request*'s timeouts below the ones it asked for."""
        return _phases(request.extensions.get("timeout")) != _requested(request)

    # Attempts.

    @property
    def attempt(self) -> int:
        """How many sends the call has begun: 0 before the first, then 1, 2, ..."""
        return self._attempt

    @property
    def progress(self) -> SendProgress:
        """The current attempt's send progress, fresh for each attempt."""
        return self._progress

    def begin_attempt(self) -> int:
        """Record that a send begins, reset the send progress, and return the attempt's number (from 1)."""
        self._attempt += 1
        self._earlier.append(self._progress)
        self._progress = SendProgress()
        return self._attempt

    def withdraw_attempt(self) -> None:
        """Record that the attempt just begun was never sent (its rate-budget turn came too late): it does not count.

        The send progress is the attempt's before it again, so a call that ends on that attempt's failure is judged by
        what that attempt sent: a network failure it reached the network with still counts against the origin.
        """
        self._attempt -= 1
        self._progress = self._earlier.pop()

    @property
    def sent(self) -> bool:
        """Whether any byte of the call can have reached the network, by any attempt (see :meth:`mark_sent`)."""
        return self._sent

    def mark_sent(self) -> None:
        """Record that an attempt of the call may have written a byte, which no later attempt can undo."""
        self._sent = True

    # Notes and events.

    @property
    def notes(self) -> tuple[str, ...]:
        """The lines layers added about the call, in order."""
        return tuple(self._notes)

    def add_note(self, note: str) -> None:
        """Add *note*, a line with no credential in it, for the error the call may raise."""
        self._notes.append(note)

    @property
    def observed(self) -> bool:
        """Whether the client has observers, so a layer can skip building an event nobody receives."""
        return self._emitter.active

    def emit(self, event: Event) -> None:
        """Deliver *event* to the client's observers."""
        self._emitter.emit(event)

    # Per-layer data.

    def get[T](self, slot: Slot[T]) -> T | None:
        """Return the value put in *slot*, or ``None``."""
        # A slot is only ever filled through put(), with a value of its own type.
        return cast("T | None", self._slots.get(slot))

    def put[T](self, slot: Slot[T], value: T) -> None:
        """Put *value* in *slot*."""
        self._slots[slot] = value


#: The call, attempt progress and attempt number the current task is sending for, set by the retry layer around each
#: send. Every hedge sends in a task of its own, so each sees its own attempt here, while the call's ``progress`` and
#: ``attempt`` are the latest.
SENDING: Final = ContextVar[tuple[CallContext, SendProgress, int] | None]("headgate_sending", default=None)


def progress_of(context: CallContext) -> SendProgress:
    """Return the progress of the attempt this task sends for *context* (:data:`SENDING`), else its latest attempt's."""
    sending = SENDING.get()
    return sending[1] if sending is not None and sending[0] is context else context.progress


@final
@sealed("read the view call_view(request) returns")
@dataclass(frozen=True, slots=True)
class CallView:
    """A read-only view of the call a request belongs to, taken when :func:`call_view` is called.

    * ``call``: the :class:`~headgate.events.CallInfo` every event about the call carries, as its ``call``: its method,
      URL, absolute URL and template (the t-string the URL was rendered from, or ``None``).
    * ``attempt``: how many sends the call has begun, so inside a middleware 1 on the first send and 2 on the first
      retry (or hedge).
    * ``remaining``: the seconds left before the call's deadline (negative once past it), or ``None`` without one.
    """

    call: CallInfo
    attempt: int
    remaining: float | None


def call_view(request: httpx2.Request) -> CallView | None:
    """Return a view of the call *request* belongs to, now, or ``None`` for a request no client call built.

    A middleware reads it to tell its call apart (by its template), to know a re-send from a first send, and to
    leave a slow step out when the deadline is near. Every reading is fresh: the attempt and the time left are the
    call's as they stand.
    """
    context = CallContext.find(request)
    if context is None:
        return None
    sending = SENDING.get()
    attempt = sending[2] if sending is not None and sending[0] is context else context.attempt
    return CallView(call=context.info, attempt=attempt, remaining=context.remaining())
