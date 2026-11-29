# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A kit for testing a client built on headgate, without patching anything private.

* :class:`FakeTransport`: the network, as a route table of canned replies with a log of what was sent; pass it as
  ``HttpOptions(transport=...)``, or to :func:`fake_network` around building an SDK that fixes its own transport,
  which yields a :class:`FakeNetwork` holding the clients built in its block.
* :class:`FaultyTransport`: a network that fails on a schedule (a connect failure, a status, a connection dropped
  while the request or the response is under way, a slow answer, a refused HTTP/2 stream) and records what each
  attempt sent.
* :class:`TestClock`: a manual clock whose sleep advances it; :meth:`TestClock.install` builds clients on it.
* :func:`instant_waits`: clients whose waits (a retry's backoff, a rate budget's pacing) return at once, and
  :func:`policy_disabled`: clients with no retry, breaker or pacing at all.
* :class:`CassetteFilter`: vcrpy / pytest-recording filters that keep credentials and token mints out of cassettes.
* :func:`check_codec`: the promises a :class:`~headgate.Codec` of your own must keep, checked in one call.
* :func:`cache_of`, :func:`budget_for` and :func:`breakers_of`: what a client was built with, read back: its cache,
  the rate budget a request spends from, and the registry its breakers live in, from a client the SDK holds, found in
  ``fake_network``'s ``net.clients``.

The context managers act on the clients **constructed** inside their block (an SDK that fixes its options where it
builds its ``Client`` leaves no other way in), so build the SDK inside them, typically in a fixture:
:func:`fake_network` puts every client built in its block on a transport of the test's (and a client built before it
refuses to send inside it), :meth:`TestClock.install` on a test clock, :func:`instant_waits` makes their waits
instant, and :func:`policy_disabled` switches their call policy off::

    @pytest.fixture
    def sdk() -> Iterator[MySdk]:
        with fake_network(FakeTransport().reply("GET", "/v1/x", 200)), instant_waits():
            yield MySdk(api_key="test")
"""

from headgate._core import policy_disabled
from headgate._core import rehome as _rehome
from headgate.testing._codec import check_codec
from headgate.testing._faults import (
    ConnectFail,
    DropMidBody,
    DropMidResponse,
    FaultCall,
    FaultyTransport,
    PoolFull,
    RefusedStream,
    Respond,
    Slow,
    Step,
)
from headgate.testing._inspect import breakers_of, budget_for, cache_of
from headgate.testing._recording import CassetteFilter, RecordedRequest
from headgate.testing._time import TestClock, instant_waits
from headgate.testing._transport import FakeNetwork, FakeTransport, Reply, UnmatchedRequestError, fake_network

__all__ = [
    "CassetteFilter",
    "ConnectFail",
    "DropMidBody",
    "DropMidResponse",
    "FakeNetwork",
    "FakeTransport",
    "FaultCall",
    "FaultyTransport",
    "PoolFull",
    "RecordedRequest",
    "RefusedStream",
    "Reply",
    "Respond",
    "Slow",
    "Step",
    "TestClock",
    "UnmatchedRequestError",
    "breakers_of",
    "budget_for",
    "cache_of",
    "check_codec",
    "fake_network",
    "instant_waits",
    "policy_disabled",
]

_rehome(__name__, globals())
