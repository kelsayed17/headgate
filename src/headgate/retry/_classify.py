# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Classify one attempt's result: an answer to return, or a failure, and whether re-sending it is safe.

The rules, in order:

* A response whose status is not in the policy's ``statuses`` is an answer (unless ``x-should-retry: true`` on an
  error status says otherwise). Only network failures (:data:`~headgate.retry._policy.NETWORK_ERRORS`) are classified
  at all; anything else propagates at once, and a failure re-sending cannot cure
  (:data:`~headgate.retry._policy.UNRETRYABLE_ERRORS`: a local mistake, a redirect loop) is never retried.
* ``x-should-retry: true|false`` on an error status (400 and up) decides when the policy respects it: the server knows
  whether a re-send is safe. On a success or a redirect it is ignored, so no answer is ever sent again.
* A failure that proves the request was not processed is retryable for every method: 425 Too Early (RFC 8470), and an
  HTTP/2 stream the server reset with ``REFUSED_STREAM`` (RFC 9113 §8.7).
* An idempotent method (the policy's ``methods``), or a request carrying an idempotency key, is retryable.
* Any other request is retryable only when nothing of it was written. That is decided from the attempt's
  :class:`~headgate._core.SendProgress` when a layer reported it (a connection obtained and zero bytes written), and
  otherwise from the exception's type (:data:`~headgate.retry._policy.NEVER_SENT_ERRORS`).

**HTTP/2 detection.** httpcore2 raises ``RemoteProtocolError`` with the h2 ``StreamReset`` event as its argument, and
httpx2 re-raises it as its own ``RemoteProtocolError`` chained from that, so the error code is read from the cause
chain (by duck typing: this package does not import h2). A GOAWAY whose last stream id is below the request's stream is
handled inside httpcore2, which moves the request to a new connection itself, so it never reaches this layer; a GOAWAY
that covers the request's stream may have been processed and follows the ordinary rules.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx2

from headgate._core import retry_after_of
from headgate.retry._policy import NEVER_SENT_ERRORS, UNRETRYABLE_ERRORS

if TYPE_CHECKING:
    from headgate._core import SendProgress
    from headgate.retry._policy import RetryPolicy

__all__ = ["Attempted", "Verdict", "classify", "nothing_sent", "refused_stream", "untaken"]

#: The HTTP/2 error code a server resets a stream with when it did no processing on it (RFC 9113 §7).
_REFUSED_STREAM: Final = 0x7

#: The answers a server gives without taking the request: a 401, which an auth answers by sending the request again
#: with a credential (RFC 9110: the request "has not been applied"), and a 307 or 308, which asks for the same request
#: at another URI. A 301, 302 or 303 may come once the server took it, as a 303 answering a POST does.
_UNTAKEN: Final = frozenset({401, 307, 308})

#: How far down an exception's cause chain the stream reset is looked for.
_CAUSE_DEPTH: Final = 4

#: The status RFC 8470 defines for a request the server will not process yet: it was not processed.
_TOO_EARLY: Final = 425

#: The lowest error status: below it a response is a success or a redirect, an answer whatever ``x-should-retry`` says.
_FIRST_ERROR: Final = 400


@dataclass(frozen=True, slots=True)
class Verdict:
    """What an attempt's result is: a ``failure`` or an answer, whether it is ``retryable``, and why, for events."""

    failure: bool
    retryable: bool
    reason: str
    retry_after: float | None = None


#: The verdict on an answer: nothing to retry.
_ANSWER = Verdict(failure=False, retryable=False, reason="answered")


def refused_stream(exc: BaseException) -> bool:
    """Return whether *exc* is an HTTP/2 stream reset with ``REFUSED_STREAM``, looking down its cause chain."""
    current: BaseException | None = exc
    for _ in range(_CAUSE_DEPTH):
        if current is None:
            return False
        for arg in current.args:
            if type(arg).__name__ == "StreamReset" and getattr(arg, "error_code", None) == _REFUSED_STREAM:
                return True
        current = current.__cause__
    return False


@dataclass(frozen=True, slots=True)
class Attempted:
    """What the request was, for classification: its method, whether it carries an idempotency key, and its progress."""

    method: str
    keyed: bool
    progress: SendProgress


def nothing_sent(progress: SendProgress, result: httpx2.Response | Exception | None) -> bool:
    """Return whether no byte of an attempt can have been written, given its *progress* and *result*.

    An answer proves the request was written. Otherwise the reported progress decides: a byte written, or a connection
    that wrote none. A transport that reports nothing is judged by the exception's type (``NEVER_SENT_ERRORS``), and an
    attempt cut short (*result* ``None``, the send cancelled) by whether it was handed to the network at all.
    """
    if isinstance(result, httpx2.Response) or progress.bytes_sent:
        return False
    if progress.connected:
        return True
    if result is None:
        return not progress.dispatched
    return isinstance(result, NEVER_SENT_ERRORS)


def untaken(result: httpx2.Response | Exception) -> bool:
    """Return whether *result* is an answer a server gives without taking the request: a 401, a 307 or a 308."""
    return isinstance(result, httpx2.Response) and result.status_code in _UNTAKEN


def _should_retry(response: httpx2.Response, policy: RetryPolicy) -> bool | None:
    """Return the server's ``x-should-retry`` answer to an error status, or ``None``: none, or the policy ignores it."""
    if not policy.respect_should_retry or response.status_code < _FIRST_ERROR:
        return None
    header = response.headers.get("x-should-retry", "").strip().lower()
    return {"true": True, "false": False}.get(header)


def _classify_response(
    response: httpx2.Response, attempted: Attempted, policy: RetryPolicy, now: float | None
) -> Verdict:
    """Classify a response by its status, the server's ``x-should-retry``, and the method's safety."""
    status = response.status_code
    should = _should_retry(response, policy)
    if status not in policy.statuses and should is not True:
        return _ANSWER
    retry_after = retry_after_of(response, now=now)
    reason = str(status)
    if should is not None:
        return Verdict(failure=True, retryable=should, reason=reason, retry_after=retry_after)
    safe = status == _TOO_EARLY or attempted.method in policy.methods or attempted.keyed
    return Verdict(failure=True, retryable=safe, reason=reason, retry_after=retry_after)


def _classify_error(exc: Exception, attempted: Attempted, policy: RetryPolicy) -> Verdict:
    """Classify a network failure: a futile one never, a refused stream always, otherwise by safety."""
    reason = type(exc).__name__
    if isinstance(exc, UNRETRYABLE_ERRORS):
        return Verdict(failure=True, retryable=False, reason=reason)
    if refused_stream(exc):
        return Verdict(failure=True, retryable=True, reason="REFUSED_STREAM")
    safe = attempted.method in policy.methods or attempted.keyed or nothing_sent(attempted.progress, exc)
    return Verdict(failure=True, retryable=safe, reason=reason)


def classify(
    result: httpx2.Response | Exception, attempted: Attempted, policy: RetryPolicy, *, now: float | None = None
) -> Verdict:
    """Return the verdict on *result*, one attempt of the request *attempted* under *policy*.

    *now* is the Unix time a ``Retry-After`` HTTP-date is read against when the response sends no ``Date``; the
    system's wall clock without one.
    """
    if isinstance(result, httpx2.Response):
        return _classify_response(result, attempted, policy, now)
    return _classify_error(result, attempted, policy)
