# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""What a client was built with, read back: its cache, and the rate budget a request spends from.

An SDK fixes its client's options where it builds it, so its tests check what it configured by reading it back: the
cache it keeps (whose ``methods``, ``paths`` and ``statuses`` say what it stores) and the rate budget a path spends
from. Neither sends anything.
"""

from headgate import CallUrl, Client, HttpCache
from headgate._client import built_with, call_url_text
from headgate.breaker import BreakerRegistry
from headgate.ratelimit._budget import RateBudget
from headgate.ratelimit._rate import UNPACED

__all__ = ["breakers_of", "budget_for", "cache_of"]


def cache_of(client: Client) -> HttpCache | None:
    """Return the :class:`~headgate.HttpCache` *client* was built with (``CallPolicy(cache=...)``), or ``None``."""
    return built_with(client).cache


def budget_for(client: Client, url: CallUrl | None = None) -> RateBudget | None:
    """Return the :class:`~headgate.RateBudget` a request to *url* spends from, as the client's rate layer chooses it.

    *url* is what a verb takes, a literal, a t-string (escaped) or an absolute ``httpx2.URL``, joined to the client's
    ``base_url`` as a verb's is, and refused as a verb refuses it; the first :class:`~headgate.Route` whose fragment
    its path holds names the budget, when it sets ``rate=``. Without a *url*, it is the client's default budget: the
    one every request that no route names a rate for spends from, built from ``rate=``. A
    :class:`~headgate.RateBudget` passed as ``rate=`` is returned as it is, so two clients sharing it return the same
    object. ``None`` is a request nothing paces: one of a client given no ``rate=``, of a route's ``rate=None``, or of a
    client built with its call policy off (:func:`~headgate.testing.policy_disabled`). Such a request still waits out
    the pauses a server asks for.

    :raises TypeError: and ``ValueError`` for a *url* a verb refuses, as the verb raises them.
    """
    built = built_with(client)
    if url is None:
        budget = built.budgets.default
    else:
        budget = built.budgets.for_request(built.http.build_request("GET", call_url_text(url)))
    # The budget the rate layer builds where nothing paces, which only the server's pauses stop.
    return None if budget.rate is UNPACED else budget


def breakers_of(client: Client) -> BreakerRegistry | None:
    """Return the :class:`~headgate.breaker.BreakerRegistry` *client*'s breakers live in, or ``None`` without a breaker.

    It is the client's own, built from its ``BreakerPolicy``, or the shared one it was given as ``breaker=``. Read its
    breakers' states with :func:`headgate.health.breaker_snapshots`.
    """
    return built_with(client).breakers
