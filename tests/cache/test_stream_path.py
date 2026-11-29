# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""What a cached client sends straight through, and what it still bounds, labels and checks.

A cache holds a body whole only where that buys something: a GET its rules name, read by a verb. A stream, a request
the rules do not name and a POST go to the network as they arrive, never read ahead and never shared. A second send of
one call (a hedge) fetches for itself. The deferred write of a miss ends with the call's deadline. A raw UTF-8 header
value passes through, a tracer's headers do not keep identical GETs apart, a guarded client never hits what an
unguarded one fetched, and a per-call ``cache_ttl`` is checked before anything is sent.
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import math
import os
import sys
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast, override

import httpx2
import pytest

from headgate import CallPolicy, Client, HttpCache, HttpOptions, Method, SecurityOptions, as_bytes
from headgate._core import CallContext, CallInfo
from headgate.cache import Partition
from headgate.cache._credentials import _GUARD_LABELS, CredentialScope, _guard_label, _GuardEntry
from headgate.errors import ForbiddenDestinationError
from headgate.events import CacheOutcome
from headgate.security import forbidden_reason
from headgate.testing import TestClock
from tests.cache._helpers import (
    NETWORK_BODY,
    FaultyStorage,
    Network,
    cache_transport,
    outcomes,
    series_rules,
    stub_client,
)
from tests.observe.test_otel import Telemetry
from tests.support.events import Recorder
from tests.support.responses import RESPONSE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from hishel import AsyncSqliteStorage, Entry, Request, Response

_URL: Final = "https://x/series"
_FIRST: Final = b"data: one\n\n"
_REST: Final = b"data: two\n\n"
#: How many requests a test sends of one thing.
_PAIR: Final = 2


class _Trickle(httpx2.AsyncByteStream):
    """A body whose first chunk arrives at once and whose rest waits for *gate*, as an event stream's does."""

    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _FIRST
        await self._gate.wait()
        yield _REST


class _Events(httpx2.AsyncBaseTransport):
    """The network leg: counts sends, and answers each with a :class:`_Trickle` the test releases."""

    def __init__(self) -> None:
        self.sent = 0
        self.gate = asyncio.Event()

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sent += 1
        return httpx2.Response(httpx2.codes.OK, stream=_Trickle(self.gate))


# H6: a stream, a POST and a request the rules do not name are never read ahead.


@pytest.mark.parametrize("failing", [None, "get_entries"], ids=["cached", "degraded"])
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_streams_open_before_their_bodies_end_each_on_its_own_download(
    method: Method, failing: str | None, storage: AsyncSqliteStorage
) -> None:
    """Open two identical streams on a cached client while their bodies are still arriving, one send each.

    Also when the storage fails the lookup, so the stream is redone live.
    """
    network = _Events()
    faulty = FaultyStorage(storage, ValueError("corrupt"), failing=failing)
    client = stub_client(transport=network, cache=HttpCache(storage=faulty, ttl=None))
    async with (
        client,
        asyncio.timeout(5),
        client.stream("series", method=method) as one,
        client.stream("series", method=method) as two,
    ):
        bodies = [aiter(one.aiter_bytes()), aiter(two.aiter_bytes())]
        firsts = [await anext(body) for body in bodies]
        network.gate.set()
        rests = [b"".join([chunk async for chunk in body]) for body in bodies]

    assert firsts == [_FIRST, _FIRST]
    assert rests == [_REST, _REST]
    assert network.sent == _PAIR


@pytest.mark.parametrize(("method", "url"), [("POST", _URL), ("GET", "https://x/other")], ids=["post", "unnamed-path"])
async def test_a_request_the_cache_does_not_name_is_handed_up_unread(
    method: str, url: str, storage: AsyncSqliteStorage
) -> None:
    """Hand up a POST, or a GET of a path the rules leave out, before its body has arrived."""
    network = _Events()
    transport = cache_transport(storage, network, rules=series_rules())

    response = await asyncio.wait_for(transport.handle_async_request(httpx2.Request(method, url)), timeout=5)
    network.gate.set()

    assert await response.aread() == _FIRST + _REST


# M10: a hedge never waits on its own call's first send.


class _FirstHangs(httpx2.AsyncBaseTransport):
    """The network leg: the first send never answers, every later one answers at once."""

    def __init__(self) -> None:
        self.sent = 0
        self.arrived = asyncio.Event()

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sent += 1
        self.arrived.set()
        if self.sent == 1:
            await asyncio.Event().wait()
        return httpx2.Response(httpx2.codes.OK, content=NETWORK_BODY)


async def test_a_second_send_of_one_call_fetches_for_itself(storage: AsyncSqliteStorage) -> None:
    """Answer a hedge from its own send, though its call's first send of the same GET is still in flight."""
    network = _FirstHangs()
    transport = cache_transport(storage, network)
    context = CallContext(CallInfo(method="GET", url=_URL, full_url=_URL))
    first, hedge = httpx2.Request("GET", _URL), httpx2.Request("GET", _URL)
    context.attach(first)
    context.attach(hedge)

    stuck = asyncio.create_task(transport.handle_async_request(first))
    await network.arrived.wait()
    try:
        response = await asyncio.wait_for(transport.handle_async_request(hedge), timeout=5)
    finally:
        stuck.cancel()

    assert await response.aread() == NETWORK_BODY
    assert network.sent == _PAIR


# M17: the deferred write of a miss ends with the call's deadline.


class _HungWrites(FaultyStorage):
    """A storage whose writes never finish."""

    @override
    async def create_entry(
        self, request: Request, response: Response, key: str, *, ttl: float | None = None, tti: float | None = None
    ) -> Entry:
        return await asyncio.Future["Entry"]()  # never resolved


async def test_a_hung_write_ends_with_the_deadline_and_is_reported_unstored(storage: AsyncSqliteStorage) -> None:
    """Return a verb's answer by its deadline though the write of its miss hangs, and report the answer unstored."""
    recorder = Recorder()
    client = stub_client(
        transport=Network(), cache=HttpCache(storage=_HungWrites(storage), ttl=None), observers=(recorder,)
    )
    async with client, asyncio.timeout(5):
        body = await client.get("series", expect=as_bytes, deadline=0.2)

    assert body == NETWORK_BODY
    assert outcomes(recorder) == [CacheOutcome.MISS, CacheOutcome.UNSTORED]


class _WritesOnTheTestClock(FaultyStorage):
    """A storage whose writes sleep an hour on a test clock before they would begin."""

    def __init__(self, inner: AsyncSqliteStorage, clock: TestClock) -> None:
        """Delegate to *inner*, sleeping on *clock* first."""
        super().__init__(inner)
        self._clock = clock

    @override
    async def create_entry(
        self, request: Request, response: Response, key: str, *, ttl: float | None = None, tti: float | None = None
    ) -> Entry:
        await self._clock.sleep(3600.0)
        return await super().create_entry(request, response, key, ttl=ttl, tti=tti)


async def test_a_write_hung_on_the_test_clock_ends_with_the_deadline_on_that_clock(storage: AsyncSqliteStorage) -> None:
    """Cut a write that sleeps on a ``TestClock`` off at the call's deadline on that clock, without waiting it out."""
    clock = TestClock()
    with clock.install():
        client = stub_client(
            transport=Network(), cache=HttpCache(storage=_WritesOnTheTestClock(storage, clock), ttl=None)
        )

    async with client, asyncio.timeout(1.0):
        body = await client.get("series", expect=as_bytes, deadline=5.0)

    assert (body, clock()) == (NETWORK_BODY, pytest.approx(5.0))


class _StallsMidBody(FaultyStorage):
    """A real storage whose first write hands it half the body, then stalls before the rest."""

    stalled = False

    @override
    async def create_entry(
        self, request: Request, response: Response, key: str, *, ttl: float | None = None, tti: float | None = None
    ) -> Entry:
        if not self.stalled:
            self.stalled = True
            response = dataclasses.replace(response, stream=_half_then_stall())
        return await super().create_entry(request, response, key, ttl=ttl, tti=tti)


async def _half_then_stall() -> AsyncIterator[bytes]:
    """Yield the first half of :data:`NETWORK_BODY`, then never the rest."""
    yield NETWORK_BODY[: len(NETWORK_BODY) // 2]
    await asyncio.Event().wait()


async def test_a_write_cut_off_mid_body_is_never_served(storage: AsyncSqliteStorage) -> None:
    """Fetch again after a write the deadline cut off partway, rather than serve the half that was written."""
    network = Network()
    recorder = Recorder()
    client = stub_client(
        transport=network, cache=HttpCache(storage=_StallsMidBody(storage), ttl=None), observers=(recorder,)
    )
    async with client, asyncio.timeout(5):
        first = await client.get("series", expect=as_bytes, deadline=0.2)
        second = await client.get("series", expect=as_bytes)

    assert first == second == NETWORK_BODY
    assert outcomes(recorder)[:2] == [CacheOutcome.MISS, CacheOutcome.UNSTORED], "the deadline cut the first write off"
    assert network.calls == _PAIR, "the half-written entry was not a hit"


# M20: a raw UTF-8 header value passes through.

_DISPOSITION: Final = 'attachment; filename="café.csv"'.encode()


class _Report(httpx2.AsyncBaseTransport):
    """The network leg: answers with a raw UTF-8 ``Content-Disposition`` and a ``Set-Cookie``."""

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        headers = [(b"content-disposition", _DISPOSITION), (b"set-cookie", b"session=1")]
        return httpx2.Response(httpx2.codes.OK, headers=headers, content=b"a,b")


@pytest.mark.parametrize("cached", [False, True], ids=["uncached", "cached"])
async def test_a_raw_utf8_header_value_is_handed_up_as_sent(storage: AsyncSqliteStorage, *, cached: bool) -> None:
    """Read a response whose ``Content-Disposition`` holds raw UTF-8, keeping the value's bytes."""
    client = stub_client(transport=_Report(), cache=HttpCache(storage=storage, ttl=None) if cached else None)
    async with client:
        response = await client.get("series", expect=RESPONSE)

    assert (b"content-disposition", _DISPOSITION) in response.headers.raw
    assert response.content == b"a,b"


# M27: a tracer's headers do not keep identical GETs apart.


class _Gated(httpx2.AsyncBaseTransport):
    """The network leg: counts sends, and holds each until the test opens the gate."""

    def __init__(self) -> None:
        self.sent = 0
        self.arrived = asyncio.Event()
        self.gate = asyncio.Event()

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sent += 1
        self.arrived.set()
        await self.gate.wait()
        return httpx2.Response(httpx2.codes.OK, content=NETWORK_BODY)


async def test_traced_identical_gets_share_one_download(storage: AsyncSqliteStorage) -> None:
    """Share one download between identical GETs that OpenTelemetry gives different ``traceparent`` headers."""
    network = _Gated()
    telemetry = Telemetry()
    client = Client(
        base_url="https://x",
        policy=CallPolicy(cache=HttpCache(storage=storage, ttl=None)),
        http=HttpOptions(transport=network),
        observers=(telemetry.observer,),
        middleware=(telemetry.observer,),
    )
    async with client, asyncio.timeout(5):
        calls = [asyncio.create_task(client.get("series", expect=as_bytes)) for _ in range(_PAIR)]
        await network.arrived.wait()
        for _ in range(20):
            await asyncio.sleep(0)
        network.gate.set()
        bodies = await asyncio.gather(*calls)

    assert bodies == [NETWORK_BODY, NETWORK_BODY]
    assert network.sent == 1


# M2: a guarded client never hits what an unguarded one fetched.


class _Names:
    """A resolver answering from *table*."""

    def __init__(self, **table: str) -> None:
        self._table = table

    async def __call__(self, host: str, _port: int) -> Sequence[str]:
        return (self._table[host],)


@pytest.mark.parametrize("partition", list(Partition))
async def test_a_guarded_client_is_never_served_an_unguarded_clients_entry(
    partition: Partition, storage: AsyncSqliteStorage
) -> None:
    """Refuse an internal host on a guarded client, though an unguarded one on its storage stored that host's body."""
    cache = HttpCache(storage=storage, ttl=None, partition=partition)
    unguarded = stub_client(transport=Network(), cache=cache)
    guarded = Client(
        base_url="https://x",
        policy=CallPolicy(cache=cache),
        http=HttpOptions(security=SecurityOptions(block_private_hosts=True, resolver=_Names(x="10.0.0.5"))),
    )
    async with unguarded, guarded:
        assert await unguarded.get("series", expect=as_bytes) == NETWORK_BODY
        with pytest.raises(ForbiddenDestinationError):
            await guarded.get("series", expect=as_bytes)


def _admit_everything(address: object) -> str | None:
    """Refuse no address: a check laxer than the default one."""
    del address
    return None


@pytest.mark.parametrize("partition", list(Partition))
async def test_a_guarded_client_is_never_served_an_entry_a_laxer_guard_fetched(
    partition: Partition, storage: AsyncSqliteStorage
) -> None:
    """Refuse an internal host on a strict client, though a client whose check admits it stored that host's body.

    A cache hit is not vetted, so each guard keeps entries of its own: two guards with different checks never share.
    """
    cache = HttpCache(storage=storage, ttl=None, partition=partition)
    names = _Names(x="10.0.0.5")
    lax = stub_client(
        transport=Network(),
        cache=cache,
        http=HttpOptions(security=SecurityOptions(block_private_hosts=True, resolver=names, check=_admit_everything)),
    )
    strict = Client(
        base_url="https://x",
        policy=CallPolicy(cache=cache),
        http=HttpOptions(security=SecurityOptions(block_private_hosts=True, resolver=names)),
    )
    async with lax, strict:
        assert await lax.get("series", expect=as_bytes) == NETWORK_BODY
        with pytest.raises(ForbiddenDestinationError):
            await strict.get("series", expect=as_bytes)


async def test_clients_with_one_guard_share_their_cache_entries(storage: AsyncSqliteStorage) -> None:
    """Serve a client the entry another client with the very same check and resolver fetched: one guard, one label."""
    cache = HttpCache(storage=storage, ttl=None)
    names = _Names(x="8.8.8.8")
    network = Network()
    security = SecurityOptions(block_private_hosts=True, resolver=names, check=_admit_everything)
    first, second = (stub_client(transport=network, cache=cache, http=HttpOptions(security=security)) for _ in "ab")
    async with first, second:
        assert await first.get("series", expect=as_bytes) == NETWORK_BODY
        assert await second.get("series", expect=as_bytes) == NETWORK_BODY

    assert network.calls == 1, "the second client was served the first one's entry"


class _Tenant:
    """A tenant whose resolver is a bound method: the guard's label must not keep the tenant alive."""

    async def resolve(self, host: str, port: int) -> Sequence[str]:
        """Answer every name with a public address."""
        del host, port
        return ("8.8.8.8",)


async def test_a_guards_cache_label_keeps_its_resolver_no_longer_than_its_clients(storage: AsyncSqliteStorage) -> None:
    """Free a guard's resolver and what it holds once its clients are gone, though the cache labeled their entries."""
    tenant = _Tenant()
    alive = weakref.ref(tenant)
    labels = len(_GUARD_LABELS)
    client = stub_client(
        transport=Network(),
        cache=HttpCache(storage=storage, ttl=None),
        http=HttpOptions(security=SecurityOptions(block_private_hosts=True, resolver=tenant.resolve)),
    )
    async with client:
        assert await client.get("series", expect=as_bytes) == NETWORK_BODY
    assert len(_GUARD_LABELS) == labels + 1
    del client, tenant
    gc.collect()

    assert alive() is None
    assert len(_GUARD_LABELS) == labels, "the guard's label went with its last client"


async def test_clients_given_one_objects_method_share_their_cache_entries(storage: AsyncSqliteStorage) -> None:
    """Serve a client the entry another fetched when each was given ``tenant.resolve``: one object, one function.

    Each read of the method builds a new one, so a guard told by its resolver's identity alone gave each client a
    label of its own, and the second client fetched again what the first had stored.
    """
    cache = HttpCache(storage=storage, ttl=None)
    tenant = _Tenant()
    network = Network()
    first, second = (
        stub_client(
            transport=network,
            cache=cache,
            http=HttpOptions(security=SecurityOptions(block_private_hosts=True, resolver=tenant.resolve)),
        )
        for _ in "ab"
    )
    async with first, second:
        assert await first.get("series", expect=as_bytes) == NETWORK_BODY
        assert await second.get("series", expect=as_bytes) == NETWORK_BODY

    assert network.calls == 1, "the second client was served the first one's entry"


@dataclass(frozen=True, slots=True)
class _SlottedNames:
    """A resolver that takes no weak reference, as a slotted dataclass does: every name has a public address."""

    address: str = "8.8.8.8"

    async def __call__(self, host: str, port: int) -> Sequence[str]:
        """Answer every name with the public address."""
        del host, port
        return (self.address,)


async def test_a_guards_label_goes_with_its_last_client_though_its_resolver_takes_no_weak_reference(
    storage: AsyncSqliteStorage,
) -> None:
    """Drop the label of a guard whose resolver takes no weak reference once its last client is gone.

    The entry held such a resolver for the whole process beside the default check, which is never collected, so the
    table grew by a resolver, and all it held, with every client built and closed.
    """
    labels = len(_GUARD_LABELS)
    for _ in range(3):
        client = stub_client(
            transport=Network(),
            cache=HttpCache(storage=storage, ttl=None),
            http=HttpOptions(security=SecurityOptions(block_private_hosts=True, resolver=_SlottedNames())),
        )
        async with client:
            assert await client.get("series", expect=as_bytes) == NETWORK_BODY
        del client
        gc.collect()

    assert len(_GUARD_LABELS) == labels


class _Sdk:
    """An SDK that owns its client and judges addresses with a method of its own, so its guard reaches its client."""

    def __init__(self, storage: AsyncSqliteStorage) -> None:
        """Build the client, guarded by this SDK's own check."""
        security = SecurityOptions(block_private_hosts=True, resolver=_Names(x="8.8.8.8"), check=self.check)
        self.client = stub_client(
            transport=Network(), cache=HttpCache(storage=storage, ttl=None), http=HttpOptions(security=security)
        )

    def check(self, address: object) -> str | None:
        """Judge each address as the default check does."""
        return forbidden_reason(cast("Any", address))


async def test_a_guard_that_reaches_its_own_client_keeps_it_no_longer_than_its_owner(
    storage: AsyncSqliteStorage,
) -> None:
    """Free an SDK whose check is its own method once it is closed and dropped, though its guard reaches its client.

    The label's entry held the guard's objects, and the finalizer that releases it held the entry, so the SDK, its
    client and its cache stayed for the life of the process.
    """
    labels = len(_GUARD_LABELS)
    sdk = _Sdk(storage)
    alive = weakref.ref(sdk)
    async with sdk.client:
        assert await sdk.client.get("series", expect=as_bytes) == NETWORK_BODY
    del sdk
    gc.collect()

    assert alive() is None
    assert len(_GUARD_LABELS) == labels


class _Judge:
    """An address check that takes a weak reference: it judges each address as the default check does."""

    def __call__(self, address: object) -> str | None:
        """Judge *address* as the default check does."""
        return forbidden_reason(cast("Any", address))


def test_a_guards_label_is_never_inherited_by_an_object_built_where_one_was_collected() -> None:
    """Draw a new label for a guard whose key names an entry left behind by an object since collected.

    An entry whose release never ran (a weak reference's callback, at the interpreter's exit) still named the address
    of a lax check that was gone, so a strict check built at that address took the lax check's label, and with it the
    entries the lax client fetched.
    """
    check, resolver, pinned = _Judge(), _Names(x="8.8.8.8"), True
    key = ((id(check),), (id(resolver),), (id(pinned),))
    gone = cast("object", _Judge())
    collected = weakref.ref(gone)
    del gone
    assert collected() is None
    reached: object = resolver
    _GUARD_LABELS[key] = _GuardEntry(b"left-behind", (collected, weakref.ref(reached), None))
    try:
        CredentialScope(guard=(check, resolver, pinned))
        assert _GUARD_LABELS[key].label != b"left-behind"
    finally:
        _GUARD_LABELS.pop(key, None)


def test_a_guards_object_collected_while_the_interpreter_exits_leaves_its_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leave a guard's entry in the table when its object is collected while the interpreter exits.

    A daemon thread frozen at exit may hold the table's lock, so dropping the entry waited on it and the process never
    exited; an entry left behind is never taken, since its reference reaches nothing.
    """
    check, resolver, pinned = _Judge(), _Names(x="8.8.8.8"), True
    CredentialScope(guard=(check, resolver, pinned))
    key = ((id(check),), (id(resolver),), (id(pinned),))
    entry = _GUARD_LABELS[key]
    monkeypatch.setattr(sys, "is_finalizing", lambda: True)
    try:
        del check
        assert _GUARD_LABELS.get(key) is entry
    finally:
        monkeypatch.undo()
        _GUARD_LABELS.pop(key, None)


#: A process that forks, then prints whether its child drew a label of its own for a guard of its own, and stored the
#: default guard's entries under the parent's label (a digest under the partition key they share).
_FORKED_LABELS: Final = r"""
import os

import httpx2

from headgate.cache._credentials import CredentialScope, _guard_label
from headgate.security import forbidden_reason


class Check:
    def __call__(self, address):
        return None


def labels():
    stored, _ = CredentialScope(guard=(forbidden_reason, None, True)).view(httpx2.Request("GET", "https://x/series"))
    return _guard_label((Check(), None, True)).hex().encode(), stored.fragment.encode()


read, write = os.pipe()
if (child := os.fork()) == 0:
    os.close(read)
    os.write(write, b"\n".join(labels()))
    os._exit(0)
os.close(write)
with os.fdopen(read, "rb") as answer:
    own, default = answer.read().split(b"\n")
os.waitpid(child, 0)
mine, parents_default = labels()
print(own != mine, default == parents_default)
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="only a platform with fork() forks a process")
async def test_a_forked_process_draws_labels_of_its_own_but_the_default_guards() -> None:
    """Draw a guard's label at random, so a forked process draws its own, and fix the default guard's, which it shares.

    Labels were counted from 0 in each process, so the first guard built in each worker forked after the import (by a
    server that preloads its app) drew the label of every sibling's first, whatever its check: a strict worker's
    client was served, from a storage they shared, what a laxer worker's had fetched. The default guard has one
    label, so forked workers share its entries whenever their clients were built, as in 0.12.1.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _FORKED_LABELS, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    async with asyncio.timeout(60):
        stdout, stderr = await process.communicate()

    assert process.returncode == 0, stderr.decode()
    assert stdout.decode().split() == ["True", "True"]


#: A process that prints how the cache's view stores the ``Accept`` of a request that sends none.
_ACCEPTLESS_VIEW: Final = r"""
import httpx2
from headgate.cache._credentials import CredentialScope

print(CredentialScope().view(httpx2.Request("GET", "https://x/series"))[1].get("accept"))
"""


async def test_a_request_sending_no_accept_matches_nothing_a_process_started_apart_stored() -> None:
    """Store a request's missing ``Accept`` as a digest under this process's key, as a sent one is.

    Every lookup compares ``Accept``, and two requests that sent none compared equal in any two processes, so a
    request whose ``Accept`` a middleware dropped was served, after a restart, what another process had stored.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _ACCEPTLESS_VIEW, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    async with asyncio.timeout(60):
        stdout, stderr = await process.communicate()
    mine = CredentialScope().view(httpx2.Request("GET", "https://x/series"))[1].get("accept")

    assert process.returncode == 0, stderr.decode()
    assert mine is not None
    assert mine == CredentialScope().view(httpx2.Request("GET", "https://x/other"))[1].get("accept")
    assert stdout.decode().strip() != mine


def test_the_default_guard_has_one_label_for_each_pinning() -> None:
    """Give the default guard's entries one label, so a client whose transport pins keeps apart from one that does not.

    A transport that looks a name up again after the guard's look reaches what the guard never vetted.
    """
    pinned = _guard_label((forbidden_reason, None, True))

    assert pinned == _guard_label((forbidden_reason, None, True))
    assert pinned != _guard_label((forbidden_reason, None, False))


class _Rebinding:
    """A resolver whose name rebinds: a public address the first time it is asked, a private one after."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, host: str, port: int) -> Sequence[str]:
        """Answer *host* with a public address once, then with a private one."""
        del host, port
        self.calls += 1
        return ("8.8.8.8",) if self.calls == 1 else ("10.0.0.5",)


async def test_a_pinned_client_is_never_served_what_an_unpinned_one_of_its_guard_fetched(
    storage: AsyncSqliteStorage,
) -> None:
    """Refuse a rebound host on a client whose transport pins, though one over a transport that does not stored it.

    Both have one check and one resolver, but the custom transport looks the name up again after the guard's look,
    which a pinned transport never does: a client keeps entries apart by whether its transport pins, too.
    """
    cache = HttpCache(storage=storage, ttl=None)
    security = SecurityOptions(block_private_hosts=True, resolver=_Rebinding())
    unpinned = stub_client(transport=Network(), cache=cache, http=HttpOptions(security=security))
    pinned = Client(base_url="https://x", policy=CallPolicy(cache=cache), http=HttpOptions(security=security))
    async with unpinned, pinned:
        assert await unpinned.get("series", expect=as_bytes) == NETWORK_BODY
        with pytest.raises(ForbiddenDestinationError):
            await pinned.get("series", expect=as_bytes)


@dataclass(frozen=True, slots=True)
class _Check:
    """An address check that takes no weak reference, as a slotted dataclass does: lax, or as strict as the default."""

    lax: bool

    def __call__(self, address: object) -> str | None:
        """Admit every address when lax, else judge it as the default check does."""
        return None if self.lax else forbidden_reason(cast("Any", address))


async def test_a_check_that_takes_no_weak_reference_never_lends_its_label(storage: AsyncSqliteStorage) -> None:
    """Refuse every strict client, though each lax client before it, now gone, fetched the body on the same storage.

    A check that takes no weak reference draws a label of its own, never stored, so a later check at its address never
    takes it: one that did was served what the lax one fetched from a host it refuses.
    """
    cache = HttpCache(storage=storage, ttl=None)
    names = _Names(x="10.0.0.5")
    for _ in range(40):
        lax = stub_client(
            transport=Network(),
            cache=cache,
            http=HttpOptions(
                security=SecurityOptions(block_private_hosts=True, resolver=names, check=_Check(lax=True))
            ),
        )
        async with lax:
            assert await lax.get("series", expect=as_bytes) == NETWORK_BODY
        del lax
        gc.collect()
        strict = Client(
            base_url="https://x",
            policy=CallPolicy(cache=cache),
            http=HttpOptions(
                security=SecurityOptions(block_private_hosts=True, resolver=names, check=_Check(lax=False))
            ),
        )
        async with strict:
            with pytest.raises(ForbiddenDestinationError):
                await strict.get("series", expect=as_bytes)


# L31: a per-call cache_ttl is checked before anything is sent.


@pytest.mark.parametrize(
    ("ttl", "error"),
    [(math.nan, ValueError), (math.inf, ValueError), (0, ValueError), (-1.0, ValueError), ("60", TypeError)],
)
async def test_a_per_call_cache_ttl_no_entry_could_live_by_is_refused(
    ttl: float, error: type[Exception], storage: AsyncSqliteStorage
) -> None:
    """Refuse a ``cache_ttl`` that is not a positive finite number of seconds, before sending."""
    network = Network()
    client = stub_client(transport=network, cache=HttpCache(storage=storage, ttl=None))
    async with client:
        with pytest.raises(error, match="cache_ttl"):
            await client.get("series", expect=as_bytes, cache_ttl=ttl)

    assert network.calls == 0
