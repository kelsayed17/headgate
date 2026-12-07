# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``cache_of`` and ``budget_for``: what a client was built with, read back without its private attributes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest

from headgate import CallPolicy, Client, HttpCache, Rate, RateBudget, Route, Timeouts
from headgate.testing import budget_for, cache_of, policy_disabled

if TYPE_CHECKING:
    from hishel import AsyncSqliteStorage

_BASE = "https://api.example/v1/"
_CANDLES = Route("candles", rate=Rate.per_second(1))


def test_the_cache_a_client_was_built_with_is_read_back(storage: AsyncSqliteStorage) -> None:
    """Return the client's ``HttpCache``, whose fields say what it stores; ``None`` without one."""
    cache = HttpCache(storage=storage, ttl=60.0, paths=["series"])
    client = Client(base_url=_BASE, policy=CallPolicy(cache=cache))

    assert cache_of(client) is cache
    assert cache_of(client.with_options(timeout=Timeouts(read=5.0))) is cache
    assert cache.paths == ("series",)
    assert cache_of(Client(base_url=_BASE)) is None


def test_the_budget_a_request_spends_from_is_read_back() -> None:
    """Return the default budget without a URL, and the budget a rule names for a URL its path matches."""
    shared = RateBudget(Rate.per_second(2))
    client = Client(base_url=_BASE, policy=CallPolicy(rate=shared, routes=(_CANDLES,)))

    assert budget_for(client) is shared
    assert budget_for(client, "products/BTC-USD") is shared
    candles = budget_for(client, "products/BTC-USD/candles")
    assert candles is not None
    assert candles is not shared
    assert candles.rate == _CANDLES.options["rate"]
    assert budget_for(client, "https://api.example/v1/products/BTC-USD/candles") is candles


def test_a_rate_becomes_the_clients_own_budget() -> None:
    """Build a client's own budget from a bare ``Rate``, as its rate layer spends it."""
    rate = Rate.per_minute(6)
    budget = budget_for(Client(base_url=_BASE, policy=CallPolicy(rate=rate)))
    assert budget is not None
    assert budget.rate == rate


def test_nothing_paces_a_request_no_rate_names() -> None:
    """Return ``None`` where nothing paces a request: no ``rate=``, a route's ``rate=None``, call policy off.

    The internal budget such a request still waits out the server's pauses on came back, a million requests a second.
    """
    free = Route("free", rate=None)
    client = Client(base_url=_BASE, policy=CallPolicy(routes=(free, _CANDLES)))
    with policy_disabled():
        off = Client(base_url=_BASE, policy=CallPolicy(rate=RateBudget(Rate.per_second(2))))

    assert budget_for(client) is None
    assert budget_for(client, "products/free") is None
    assert budget_for(client, "products/BTC-USD/candles") is not None
    assert budget_for(off) is None


def test_the_budget_of_a_url_given_as_a_call_takes_it_is_read_back() -> None:
    """Take a t-string, escaped and rendered, and an absolute ``httpx2.URL`` as ``url=``, as a call takes them.

    A t-string, which ``url=`` was not typed to take, failed in httpx2 with ``Invalid type for url``.
    """
    client = Client(base_url=_BASE, policy=CallPolicy(rate=Rate.per_second(2), routes=(_CANDLES,)))
    candles = budget_for(client, "products/BTC-USD/candles")
    product = "BTC-USD"

    assert budget_for(client, t"products/{product}/candles") is candles
    assert budget_for(client, httpx2.URL("https://api.example/v1/products/BTC-USD/candles")) is candles
    assert budget_for(client, t"products/{'candles/x'}") is budget_for(client)


@pytest.mark.parametrize(
    ("url", "error", "message"),
    [
        (httpx2.URL("candles"), TypeError, r"^a relative httpx2\.URL skips escaping"),
        (b"candles", TypeError, r"^url= takes a literal str, a t-string or an absolute httpx2\.URL"),
        ("ops:candles", ValueError, r"^url= takes a path, joined onto base_url, or an absolute http or https URL"),
    ],
    ids=["relative-url-object", "bytes", "scheme-without-host"],
)
def test_a_url_a_call_refuses_is_refused(url: object, error: type[Exception], message: str) -> None:
    """Refuse what a call refuses as its URL, with the call's own words."""
    client = Client(base_url=_BASE, policy=CallPolicy(routes=(_CANDLES,)))
    with pytest.raises(error, match=message):
        budget_for(client, cast("Any", url))


def test_the_default_timeouts_set_every_phase() -> None:
    """Resolve every phase a ``Timeouts`` leaves unset, as a client does."""
    resolved = Timeouts(read=60.0).over(Timeouts.DEFAULT)
    assert (resolved.connect, resolved.read, resolved.write, resolved.pool) == (10.0, 60.0, 10.0, 15.0)


def test_an_sdk_is_not_a_client() -> None:
    """Name the mistake of passing the SDK that holds a client, rather than fail on a missing key."""

    class _Sdk:
        def __init__(self) -> None:
            self.http = Client(base_url=_BASE)

    with pytest.raises(TypeError, match=r"^_Sdk is not a Client: pass the Client it holds$"):
        cache_of(cast("Any", _Sdk()))
