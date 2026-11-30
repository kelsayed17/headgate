# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``RetryPolicy``, ``Backoff``, ``RetryBudget`` and ``Hedge`` as values."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, get_args

import pytest

import headgate.retry
from headgate import Method, RetryPolicy
from headgate.retry import IDEMPOTENT_METHODS, RETRY_STATUSES, Backoff, Hedge, RetryShare
from headgate.retry._policy import backoff_delay, wait_after
from headgate.timing import Timing

if TYPE_CHECKING:
    from collections.abc import Callable

#: The default backoff's cap on any backoff wait.
_MAX_WAIT = 5.0

#: The default backoff factor.
_FACTOR = 0.5

# --- Validation ---


@pytest.mark.parametrize(
    ("build", "name"),
    [
        (lambda: RetryPolicy(attempts=0), "attempts"),
        (lambda: RetryPolicy(max_retry_after=-1.0), "max_retry_after"),
        (lambda: RetryPolicy(min_attempt_time=float("nan")), "min_attempt_time"),
        (lambda: Backoff(factor=-1.0), "factor"),
        (lambda: Backoff(max_wait=float("inf")), "max_wait"),
        (lambda: RetryShare(ratio=-0.1), "ratio"),
        (lambda: RetryShare(min_per_second=-1.0), "min_per_second"),
        (lambda: RetryShare(window=0.0), "window"),
        (lambda: Hedge(after=0.0), "after"),
        (lambda: Hedge(max_extra=0), "max_extra"),
    ],
)
def test_an_invalid_value_is_refused_where_it_is_written(build: Callable[[], object], name: str) -> None:
    """Refuse each out-of-range option at construction, naming it."""
    with pytest.raises(ValueError, match=name):
        build()


def test_a_hedge_is_refused_for_a_non_idempotent_method() -> None:
    """Refuse a hedge when the methods treated as idempotent include POST or PATCH."""
    with pytest.raises(ValueError, match="POST"):
        RetryPolicy(methods=frozenset({"GET", "post"}), hedge=Hedge())


def test_the_methods_are_upper_cased_and_the_collections_frozen() -> None:
    """Normalize the method names and freeze both collections, whatever iterable was given."""
    policy = RetryPolicy(methods=frozenset({"get"}), statuses=frozenset({503}))

    assert policy.methods == frozenset({"GET"})
    assert isinstance(policy.statuses, frozenset)


@pytest.mark.parametrize("method", ["GTE", "gte", "OPTIONS", "TRACE", "FETCH", "", "po\u017ft", "po\ufb05"])
def test_a_method_no_client_sends_is_refused(method: str) -> None:
    """Refuse a method no client sends, which no request would match: ``{"GTE"}`` was kept, and no GET was retried.

    Only ASCII letters change case, as for ``stream(method=)``: ``str.upper()`` makes ``POST`` of a ``post`` spelt
    with U+017F, a long s.
    """
    message = (
        r"^methods= takes the methods a client sends: DELETE, GET, HEAD, PATCH, POST, PUT and QUERY "
        rf"\(got '{method}'\), which no request it sends would match$"
    )
    with pytest.raises(ValueError, match=message):
        RetryPolicy(methods=frozenset({"GET", method}))


def test_a_policy_takes_every_method_a_client_sends() -> None:
    """Take each method the ``Method`` type names, the ones a verb or ``stream(method=)`` sends, and no other."""
    methods = frozenset(get_args(Method.__value__))

    assert RetryPolicy(methods=methods).methods == methods
    assert methods > IDEMPOTENT_METHODS


def test_the_defaults_are_the_documented_ones() -> None:
    """Retry the idempotent methods on 408, 425, 429 and the transient 5xx, under a ratio budget."""
    policy = RetryPolicy()

    assert policy.methods == IDEMPOTENT_METHODS == frozenset({"GET", "HEAD", "PUT", "DELETE", "QUERY"})
    assert policy.statuses == RETRY_STATUSES == frozenset({408, 425, 429, 500, 502, 503, 504})
    assert policy.budget == RetryShare(ratio=0.2, min_per_second=10, window=10.0)
    assert policy.hedge is None
    assert not hasattr(headgate.retry, "NO_RETRY")


def test_retry_values_hide_their_arithmetic() -> None:
    """Leave the wait between attempts to the retry layer: a policy and a backoff are values, read by their fields."""
    assert not hasattr(RetryPolicy, "wait_after")
    assert not hasattr(Backoff, "delay")


# --- Backoff ---


def test_the_backoff_scales_the_jitter_draw() -> None:
    """Multiply ``factor * 2^retry`` by the jitter draw it is given."""
    draw = 0.25
    assert backoff_delay(Backoff(), 1, draw) == _FACTOR * 2 * draw


def test_the_backoff_is_capped_even_past_the_float_exponent_range() -> None:
    """Wait at most the cap on the 1100th retry, rather than overflowing ``2.0 ** 1100``."""
    assert backoff_delay(Backoff(), 1100, 1.0) == _MAX_WAIT


def test_an_overflowing_backoff_with_a_zero_draw_waits_zero_not_nan() -> None:
    """Keep the wait finite when ``factor · 2^retry`` overflows to infinity and the jitter draws zero."""
    assert backoff_delay(Backoff(factor=2.0), 1023, 0.0) == 0.0


def test_the_default_jitter_is_a_uniform_draw() -> None:
    """Draw the default jitter, ``Timing().random``, from ``[0, 1)``: a backoff never exceeds its nominal size."""
    jitter = Timing().random
    draws = [jitter() for _ in range(100)]

    assert all(0.0 <= draw < 1.0 for draw in draws)
    assert len(set(draws)) > 1, "the draws must vary"


# --- Waits ---


def test_wait_after_waits_a_retry_after_exactly_and_backs_off_otherwise() -> None:
    """Wait the delay the failure asked for uncapped, and the backoff when it asked for none."""
    policy = RetryPolicy(backoff=Backoff())
    long_wait = 60.0

    assert wait_after(policy, long_wait, 1, 1.0) == long_wait, "past the backoff's cap: max_retry_after governs instead"
    assert wait_after(policy, 0.0, 1, 1.0) == 0.0
    assert wait_after(policy, None, 1, 1.0) == _FACTOR * 2


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (lambda: Backoff(factor=-1), "factor must be >= 0 and finite (got -1)"),
        (lambda: Backoff(max_wait=-1), "max_wait must be >= 0 and finite (got -1)"),
        (lambda: RetryShare(ratio=-1), "ratio must be >= 0 and finite (got -1)"),
        (lambda: RetryShare(min_per_second=-1), "min_per_second must be >= 0 and finite (got -1)"),
        (lambda: RetryShare(window=0), "window must be > 0 and finite (got 0)"),
        (lambda: Hedge(after=0), "after must be > 0 and finite (got 0)"),
        (lambda: RetryPolicy(max_retry_after=-1), "max_retry_after must be >= 0 and finite (got -1)"),
        (lambda: RetryPolicy(min_attempt_time=-1), "min_attempt_time must be >= 0 and finite (got -1)"),
        (
            lambda: RetryPolicy(methods=frozenset({"post", "PATCH", "GET"}), hedge=Hedge()),
            "a hedge may not be configured for non-idempotent methods (PATCH, POST)",
        ),
    ],
)
def test_a_bad_option_is_refused_by_name(build: Callable[[], object], message: str) -> None:
    """Name the option and the value refused, so the message says what to fix."""
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        build()


#: A backoff that waits its nominal delay exactly, uncapped for the retries tested.
_EXACT = Backoff(factor=1.0, max_wait=1000.0)


def test_the_backoff_doubles_with_each_retry() -> None:
    """Wait ``factor · 2^n`` before retry *n*: 2, 4, 8, 16 seconds for a factor of 1."""
    assert [backoff_delay(_EXACT, retry, 1.0) for retry in range(1, 5)] == [2.0, 4.0, 8.0, 16.0]
