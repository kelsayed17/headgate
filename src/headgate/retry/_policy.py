# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The retry policy: which failures a call is re-sent after, how often, how long apart, and within what budget.

:class:`RetryPolicy` holds every option the retry layer (:class:`~headgate.retry.RetryTransport`) reads, and the values
it is built from: :class:`Backoff` (the wait between attempts), :class:`RetryShare` (the share of traffic retries may
add, which a live :class:`RetryBudget` spends) and :class:`Hedge` (an opt-in second send for a slow idempotent
request). Each value is frozen and validates on construction, so a bad configuration fails where it is written.

The values the retry layer exchanges with the rest of the stack through a call's
:class:`~headgate._core.CallContext` are declared here as slots: :data:`RETRY_POLICY` (a call's own policy),
:data:`REPLAYABLE_BODY` (``False`` for a body that cannot be sent twice), :data:`FRESH_KEY` (the call's idempotency
key is one the policy made, not the caller's), :data:`PROCESSED` (a send of the call may have been processed) and
:data:`RETRY_OUTCOME` (what the retry layer concluded about the call's last attempt, which the client folds into the
error it raises).
"""

import math
import sys
import weakref
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, NoReturn, Self, final, override

import httpx2

from headgate._core import (
    Slot,
    check_int,
    check_kind,
    check_names,
    check_number,
    check_statuses,
    current_timing,
    refuse_none,
    refuse_pickle,
    refuse_subclass,
    sealed,
)
from headgate.retry._budget import RetryLedger

if TYPE_CHECKING:
    from collections.abc import Callable

    from headgate._core import CallContext

__all__ = [
    "FRESH_KEY",
    "IDEMPOTENCY_HEADER",
    "IDEMPOTENT_METHODS",
    "NETWORK_ERRORS",
    "NEVER_SENT_ERRORS",
    "PROCESSED",
    "REPLAYABLE_BODY",
    "RETRY_OUTCOME",
    "RETRY_POLICY",
    "RETRY_STATUSES",
    "SEND_ONCE",
    "SENT_METHODS",
    "UNRETRYABLE_ERRORS",
    "Backoff",
    "Hedge",
    "RetryBudget",
    "RetryOutcome",
    "RetryPolicy",
    "RetryShare",
    "backoff_delay",
    "is_keyed",
    "keyed_by_caller",
    "ledger_of",
    "repeatable",
    "wait_after",
]

#: The idempotent methods the client sends, re-sent after any retryable failure: the ones RFC 9110 defines as
#: idempotent, and QUERY, which its specification defines as safe and idempotent. OPTIONS, which RFC 9110 defines so
#: too, is not among them: no verb and no ``stream(method=)`` sends it.
IDEMPOTENT_METHODS: Final = frozenset({"GET", "HEAD", "PUT", "DELETE", "QUERY"})

#: The statuses re-sent by default: request timeout, too early (RFC 8470), rate limited, and the transient 5xx.
RETRY_STATUSES: Final = frozenset({408, 425, 429, 500, 502, 503, 504})

#: The exceptions the retry layer considers at all, matched with ``isinstance``: every httpx2 error and every
#: ``OSError``. The one definition of a network failure: the cache shares exactly these between waiting requests, and
#: ``Client`` maps exactly these onto ``TransportError``.
NETWORK_ERRORS: tuple[type[httpx2.HTTPError], type[OSError]] = (httpx2.HTTPError, OSError)

#: Failures that prove the request never left: no connection was obtained, so no byte of it was written. The fallback
#: rule for a transport that cannot report its send progress.
NEVER_SENT_ERRORS: tuple[type[httpx2.TransportError], ...] = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
)

#: Failures that sending the request again cannot cure, so they are never retried: the request's own fault (a header
#: httpx2 refused to encode, a scheme it cannot speak, an invalid URL), and a redirect chain past ``max_redirects``,
#: which the same request follows the same way again.
UNRETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    httpx2.LocalProtocolError,
    httpx2.UnsupportedProtocol,
    httpx2.InvalidURL,
    httpx2.TooManyRedirects,
)

#: The success a polling API answers while its job runs, asking for the same request again later.
_NOT_DONE: Final = 202

#: The statuses a policy may not name, by class, each with why no re-send could mean it, in the order they are looked
#: for: a 1xx, which httpx2 handles itself, and a 2xx but 202 or a 3xx, which answer the call.
_UNMEANT: Final = (
    (range(100, 200), "a 1xx", "httpx2 never answers with one, so it would never match"),
    (
        range(200, 300),
        "a 2xx but 202",
        (
            "it is the answer, so every call it answers would be sent again; 202, which says the work is not done "
            "yet, is the one success a call may be sent again after"
        ),
    ),
    (range(300, 400), "a 3xx", "it is the answer, a redirect or not modified, which the same request gets again"),
)

#: The methods a hedge may never be configured for: RFC 9110 does not define them as idempotent.
_UNHEDGEABLE_METHODS: Final = frozenset({"POST", "PATCH"})

#: Every method a client sends, the ones ``headgate.Method`` names: the idempotent ones, and POST and PATCH.
SENT_METHODS: Final = IDEMPOTENT_METHODS | _UNHEDGEABLE_METHODS

#: The largest exponent the backoff raises 2 to. ``2.0 ** 1024`` overflows a float, so a budget of more than 1023
#: retries would otherwise raise ``OverflowError`` instead of waiting; the clamp leaves every smaller exponent exact.
_MAX_BACKOFF_EXPONENT = 1023


def _check_non_negative(name: str, value: float) -> None:
    """Raise ``ValueError`` unless *value* is a finite number >= 0; ``TypeError`` for a ``bool`` or a non-number."""
    check_number(name, value, "a finite number of 0 or more")
    if not (math.isfinite(value) and value >= 0):
        msg = f"{name} must be >= 0 and finite (got {value})"
        raise ValueError(msg)


def _check_positive(name: str, value: float) -> None:
    """Raise ``ValueError`` unless *value* is a finite number > 0; ``TypeError`` for a ``bool`` or a non-number."""
    check_number(name, value, "a finite number above 0")
    if not (math.isfinite(value) and value > 0):
        msg = f"{name} must be > 0 and finite (got {value})"
        raise ValueError(msg)


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class Backoff:
    """Exponential backoff with full jitter: the wait before retry *n* is ``factor · 2^n`` times a uniform draw.

    ``max_wait`` caps every backoff wait; a ``Retry-After`` the response sends is waited exactly instead (see
    :attr:`RetryPolicy.max_retry_after`). The draw is the client's (``Timing.random``), so a test pins it there.
    """

    factor: float = 0.5
    max_wait: float = 5.0

    def __post_init__(self) -> None:
        """Refuse a negative, infinite or NaN factor or cap."""
        _check_non_negative("factor", self.factor)
        _check_non_negative("max_wait", self.max_wait)

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Refuse a subclass: the retry layer computes the wait from the fields, and would call no override."""
        del kwargs
        refuse_subclass(cls, Backoff, "set factor and max_wait instead; the wait is factor * 2^retry times the jitter")


@final
@sealed("set ratio, min_per_second and window, which are all the budget reads")
@dataclass(frozen=True, slots=True, kw_only=True)
class RetryShare:
    """A cap on the extra load retries add: retries in the last ``window`` seconds may not exceed a share of traffic.

    A retry (or a hedge) is allowed while the retries over the sliding window number fewer than ``ratio`` times the
    first attempts over it, plus ``min_per_second · window``, a floor so a quiet client can still retry.

    A share is a value, as a :class:`~headgate.Rate` is: a client given one in its policy keeps a budget of its own for
    each distinct share, spent by every call, view and route of that client, so an outage cannot multiply its traffic
    by the attempt count. To spend one budget across clients, build a :class:`RetryBudget` from the share and give
    every client the same object.
    """

    ratio: float = 0.2
    min_per_second: float = 10.0
    window: float = 10.0

    def __post_init__(self) -> None:
        """Refuse a negative ratio or floor, and a window that is not positive."""
        _check_non_negative("ratio", self.ratio)
        _check_non_negative("min_per_second", self.min_per_second)
        _check_positive("window", self.window)


#: The share a policy spends when it names none, and a budget built from none.
_DEFAULT_SHARE: Final = RetryShare()


@final
@sealed("share one budget between the clients whose retries it caps")
class RetryBudget:
    """Live shared state: one retry allowance, spent by every client given this same object.

    It is built from a :class:`RetryShare` and spends it over a sliding window, as a :class:`~headgate.RateBudget` is
    built from a :class:`~headgate.Rate`. Two clients whose policies name the same ``RetryBudget`` spend one window
    together: once the first has spent it, the second's retries are refused too. The window runs on the clock of the
    timing current when the budget is built (:func:`headgate.timing.current_timing`). Its ``repr`` shows the share and
    what the window holds now; what spends from it is the retry layer's own.

    :raises TypeError: for a *share* that is not a :class:`RetryShare`, and, as Python's own, for the old keywords
        (``RetryBudget(ratio=0.1)`` is now ``RetryBudget(RetryShare(ratio=0.1))``).
    """

    __slots__ = ("__weakref__", "_ledger", "_share")

    def __init__(self, share: RetryShare = _DEFAULT_SHARE) -> None:
        """Spend *share* over its window, on the current timing's clock."""
        check_kind("share", share, RetryShare, "a RetryShare, such as RetryShare(ratio=0.1)")
        self._share = share
        self._ledger = _LEDGERS[self] = RetryLedger(share, current_timing().clock)

    @property
    def share(self) -> RetryShare:
        """The share this budget spends."""
        return self._share

    def __copy__(self) -> Self:
        """Return this budget itself: a copy of a shared handle is the handle, so its holders share it."""
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        """Return this budget itself, as :meth:`__copy__` does, so a deep copy of a policy keeps sharing it."""
        del memo
        return self

    @override
    def __reduce__(self) -> NoReturn:
        """Refuse to be pickled: a live budget is state its clients share within one process, raising ``TypeError``."""
        refuse_pickle(self)

    @override
    def __repr__(self) -> str:
        retries, firsts = self._ledger.counts()
        return f"RetryBudget({self._share!r}, retries={retries}, firsts={firsts})"


@final
@sealed("set after and max_extra, which are all the retry layer reads")
@dataclass(frozen=True, slots=True, kw_only=True)
class Hedge:
    """Hedge a slow idempotent request: if no attempt has answered after ``after`` seconds, start another.

    Up to ``max_extra`` hedges run beside the first attempt; the first to answer wins and the rest are cancelled, their
    responses closed. Each hedge counts as an attempt and spends the retry budget.
    """

    after: float = 0.5
    max_extra: int = 1

    def __post_init__(self) -> None:
        """Refuse a delay that is not positive and fewer than one hedge."""
        _check_positive("after", self.after)
        check_int("max_extra", self.max_extra, "a number of extra sends, an int of at least 1")
        if self.max_extra < 1:
            msg = f"max_extra must be >= 1 (got {self.max_extra})"
            raise ValueError(msg)


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class RetryPolicy:
    """How a call is re-sent: which failures, how many sends, how long apart, and within what budget.

    * ``attempts``: sends per call, the first included (1 never retries); hedges count as sends.
    * ``methods``: the methods treated as idempotent, re-sent after any retryable failure. Any other method (POST,
      PATCH) is re-sent only when the request carries an idempotency key, when nothing of it was written, or when the
      failure proves the server did not process it (425, an HTTP/2 ``REFUSED_STREAM``). Each is one a client sends
      (:data:`~headgate.Method`), in any case; held as a ``frozenset``, upper-cased.
    * ``statuses``: the response statuses that are retryable, held as a ``frozenset``: 4xx and 5xx, and 202, which a
      polling API answers while its job runs. Any other 2xx, a 1xx or a 3xx raises ``ValueError``: it answers the call.
    * ``backoff``: the wait between attempts when the response sets no ``Retry-After``.
    * ``max_retry_after``: the longest ``Retry-After`` (or ``retry-after-ms``) that is waited, exactly. A longer one
      stops the call, and the error it raises carries the delay as ``retry_after``.
    * ``budget``: what retries spend: a :class:`RetryShare`, from which the client builds a budget of its own; a
      :class:`RetryBudget`, shared with every client given the same object; or ``None`` for no cap.
    * ``respect_should_retry``: follow a response's ``x-should-retry: true|false`` over the status rules.
    * ``hedge``: an opt-in :class:`Hedge` for the idempotent ``methods``; refused when ``methods`` include POST or
      PATCH.
    * ``min_attempt_time``: the least time left before the deadline that a retry, a hedge, or the wait before a retry
      is started with. A request's first attempt is sent with whatever time is left.
    """

    attempts: int = 3
    methods: Collection[str] = IDEMPOTENT_METHODS
    statuses: Collection[int] = RETRY_STATUSES
    backoff: Backoff = field(default_factory=Backoff)
    max_retry_after: float = 30.0
    budget: RetryShare | RetryBudget | None = field(default_factory=RetryShare)
    respect_should_retry: bool = True
    hedge: Hedge | None = None
    min_attempt_time: float = 0.05

    def __post_init__(self) -> None:
        """Validate every option, freeze the methods (upper-cased) and statuses, and refuse an unsafe hedge.

        A bare ``str`` where a collection goes (``methods="GET"``) is refused, as are a number and a one-shot iterator.
        ``None`` is refused for each option that cannot be off, saying what leaving it out does.
        """
        self._refuse_none()
        check_int("attempts", self.attempts, "a number of sends, an int of at least 1")
        if self.attempts < 1:
            msg = f"attempts must be >= 1 (got {self.attempts})"
            raise ValueError(msg)
        _check_non_negative("max_retry_after", self.max_retry_after)
        _check_non_negative("min_attempt_time", self.min_attempt_time)
        check_kind(
            "budget", self.budget, (RetryShare, RetryBudget, type(None)), "a RetryShare, a shared RetryBudget, or None"
        )
        check_kind("backoff", self.backoff, Backoff, "a Backoff, such as Backoff(factor=1.0)")
        check_kind("respect_should_retry", self.respect_should_retry, bool, "a bool")
        check_kind("hedge", self.hedge, (Hedge, type(None)), "a Hedge, or None for no hedging")
        check_names("methods", self.methods, "a collection of methods, such as ('GET', 'PUT')")
        check_statuses("statuses", self.statuses, "a collection of statuses, such as (429, 503)")
        _refuse_unmeant(self.statuses)
        _refuse_unsent(self.methods)
        methods = frozenset(method.upper() for method in self.methods)
        object.__setattr__(self, "methods", methods)
        object.__setattr__(self, "statuses", frozenset(self.statuses))
        if self.hedge is not None and (unsafe := methods & _UNHEDGEABLE_METHODS):
            msg = f"a hedge may not be configured for non-idempotent methods ({', '.join(sorted(unsafe))})"
            raise ValueError(msg)

    def _refuse_none(self) -> None:
        """Refuse ``None`` for each option that cannot be off, in a call option's words: what leaving it out does.

        ``budget=None`` and ``hedge=None`` are off: no cap and no hedging.
        """
        finite = "a finite number of 0 or more"
        refuse_none("attempts", self.attempts, "a number of sends, an int of at least 1", "send 3 at most")
        refuse_none(
            "methods",
            self.methods,
            "a collection of methods, such as ('GET', 'PUT')",
            "re-send DELETE, GET, HEAD, PUT and QUERY",
        )
        refuse_none(
            "statuses",
            self.statuses,
            "a collection of statuses, such as (429, 503)",
            "retry 408, 425, 429, 500, 502, 503 and 504",
        )
        refuse_none("backoff", self.backoff, "a Backoff, such as Backoff(factor=1.0)", "take Backoff()")
        refuse_none("max_retry_after", self.max_retry_after, finite, "wait a Retry-After of 30 seconds at most")
        refuse_none("respect_should_retry", self.respect_should_retry, "a bool", "follow x-should-retry")
        refuse_none("min_attempt_time", self.min_attempt_time, finite, "start a retry with 0.05 seconds left at least")

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Refuse a subclass: the retry layer reads the fields, and would call no override."""
        del kwargs
        refuse_subclass(
            cls,
            RetryPolicy,
            "set attempts, methods, statuses, backoff, max_retry_after, budget, respect_should_retry, hedge and "
            "min_attempt_time instead",
        )


def _refuse_unmeant(statuses: Collection[int]) -> None:
    """Refuse a status no re-send could mean (:data:`_UNMEANT`): a 1xx, a 2xx but 202, or a 3xx among *statuses*.

    :raises ValueError: naming those of the first such class found, in order, and why.
    """
    for kind, named, why in _UNMEANT:
        if found := sorted(status for status in statuses if status in kind and status != _NOT_DONE):
            msg = f"statuses= may not name {named} (got {', '.join(map(str, found))}): {why}"
            raise ValueError(msg)


def _refuse_unsent(methods: Collection[str]) -> None:
    """Refuse a method among *methods*, in any case, that no client sends (:data:`SENT_METHODS`), so none matches.

    Case is ASCII's alone: ``str.upper()`` makes ``POST`` of a ``post`` spelt with U+017F, a long s, which no client
    sends.

    :raises ValueError: naming the method as given, and the methods a client sends.
    """
    unsent = next((method for method in sorted(methods) if not _sent(method)), None)
    if unsent is not None:  # an empty name is one no client sends too
        names = sorted(SENT_METHODS)
        msg = (
            f"methods= takes the methods a client sends: {', '.join(names[:-1])} and {names[-1]} (got {unsent!r}), "
            "which no request it sends would match"
        )
        raise ValueError(msg)


def _sent(method: str) -> bool:
    """Return whether *method*, in ASCII and any case, is one a client sends (:data:`SENT_METHODS`)."""
    return method.isascii() and method.upper() in SENT_METHODS


def backoff_delay(backoff: Backoff, retry: int, draw: float) -> float:
    """Return *backoff*'s wait before retry number *retry* (from 1): the exponential times *draw*, capped.

    *draw* is a uniform draw in ``[0, 1)``, the jitter; the cap is ``backoff.max_wait``.
    """
    exponent = min(retry, _MAX_BACKOFF_EXPONENT)
    # A large factor times 2^1023 overflows to infinity, and infinity times a zero draw is NaN; the largest finite
    # float keeps the product finite while leaving every value that does not overflow exactly as it was.
    nominal = min(backoff.factor * (2.0**exponent), sys.float_info.max)
    return min(nominal * draw, backoff.max_wait)


def wait_after(policy: RetryPolicy, retry_after: float | None, retry: int, draw: float) -> float:
    """Return how long *policy* waits before retry number *retry* (from 1), after a failure that asked *retry_after*.

    *retry_after* is the delay the failed response's ``retry-after-ms`` or ``Retry-After`` asked for, as the
    attempt's classification read it, or ``None``. It is waited exactly and uncapped (the retry layer refuses one past
    ``policy.max_retry_after`` instead of waiting it); without one, the wait is :func:`backoff_delay` of *draw*.
    """
    return backoff_delay(policy.backoff, retry, draw) if retry_after is None else retry_after


@dataclass(frozen=True, slots=True)
class RetryOutcome:
    """What the retry layer concluded about a call's last attempt: whether the call is retryable, and any delay asked.

    ``failure`` says whether the policy counts the result as a failure at all (a status in ``statuses``, the server's
    ``x-should-retry: true``, or a network failure), as opposed to an answer it passes on. ``retryable`` is the
    policy's verdict on the call: the result is a failure re-sending can cure (not one of :data:`UNRETRYABLE_ERRORS`),
    and sending the call again is safe as it stands, by the call's own method and a key the caller gave it
    (:func:`repeatable`), or because none of its attempts may have been processed. ``resends`` is the verdict the retry
    layer acted on: whether it re-sends the request the attempt sent, by that request's own method and key, a fresh
    key of the policy's included. So the GET a 303 made of a POST is re-sent after a 503, though the POST is not
    retryable. *judge*, when the retry layer supplies it, applies the same rules to another result of the call (a
    failure reading the body, which happens after the retry layer has returned): see :meth:`about`.
    """

    retryable: bool
    retry_after: float | None = None
    judge: Callable[[httpx2.Response | Exception], RetryOutcome] | None = field(default=None, compare=False, repr=False)
    failure: bool = True
    resends: bool = False

    def about(self, result: httpx2.Response | Exception) -> RetryOutcome:
        """Return the policy's verdict on *result*: judged by :attr:`judge` when there is one, else this verdict."""
        return self if self.judge is None else self.judge(result)


#: The policy that sends once and never re-sends: what ``retry=None`` installs, on a policy, a route, a view or a call.
SEND_ONCE = RetryPolicy(attempts=1)

#: The header an idempotency key is read from when the call names none (a request no client call built).
IDEMPOTENCY_HEADER: Final = "Idempotency-Key"


def is_keyed(context: CallContext, request: httpx2.Request) -> bool:
    """Return whether *request*, of the call *context*, carries an idempotency key, which makes it safe to re-send.

    The key is the call's own, else the ``Idempotency-Key`` header. An empty or blank key identifies nothing.
    """
    key = context.idempotency_key or request.headers.get(IDEMPOTENCY_HEADER)
    return bool(key and key.strip())


def keyed_by_caller(context: CallContext, request: httpx2.Request) -> bool:
    """Return whether *request*, of the call *context*, carries a key the caller gave the call (:func:`is_keyed`).

    A :data:`FRESH_KEY` is none: it keeps the call's own re-sends safe, but a later call is given another.
    """
    return context.get(FRESH_KEY) is not True and is_keyed(context, request)


def repeatable(context: CallContext, request: httpx2.Request, policy: RetryPolicy) -> bool:
    """Return whether the call *context* is safe to send again whatever it sent, *request* being one of its hops.

    It is when the call's own method is one of *policy*'s ``methods``, or it carries a key of the caller's
    (:func:`keyed_by_caller`), which a later call sends again.
    """
    return context.info.method.upper() in policy.methods or keyed_by_caller(context, request)


#: The call's own retry policy, when it overrides the client's (``retry=None`` or a ``RetryPolicy``).
RETRY_POLICY = Slot[RetryPolicy]("retry")

#: ``True`` when the call's idempotency key is a fresh one the policy's ``IdempotencyKeys`` made, not the caller's.
FRESH_KEY = Slot[bool]("fresh_idempotency_key")

#: ``True`` once a send of the call, on any hop, may have been processed: it may have written something, and nothing
#: that answered it proves no server took it (a 425, a refused stream, a 401, a 307 or 308). Until then the call is safe
#: to send again whatever its method.
PROCESSED = Slot[bool]("processed")

#: ``False`` when the call's body cannot be sent a second time (a one-shot stream); absent means replayable.
REPLAYABLE_BODY = Slot[bool]("replayable_body")

#: The retry layer's verdict on the call's last attempt, read by the client into the error it raises.
RETRY_OUTCOME = Slot[RetryOutcome]("retry_outcome")


#: Each live budget's ledger. Weak, so a budget nobody holds any more goes with its ledger.
_LEDGERS: Final[weakref.WeakKeyDictionary[RetryBudget, RetryLedger]] = weakref.WeakKeyDictionary()


def ledger_of(budget: RetryBudget) -> RetryLedger:
    """Return the ledger *budget* spends through, with the clock its window runs on."""
    return _LEDGERS[budget]
