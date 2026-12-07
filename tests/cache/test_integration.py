# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``Client``'s cache: when it is engaged, hit and miss behavior, TTL threading, and a shared storage.

The cache is opt-in per client (``cache=HttpCache(storage=, ttl=)``). A client with no ``cache`` never
caches. The ``HttpCache``'s ``ttl`` is stamped on every request in hishel's ``caching`` extension by the cache transport
(the cache's rules, not the TTL, decide what is stored), and a per-call ``cache_ttl=`` wins over it. Everything
here is observed from the network leg, not the stack's internals.
"""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Unpack, cast, override

import anysqlite
import httpx2
import pytest
import time_machine

from headgate import CallOptions, CallPolicy, HttpCache, HttpOptions, Json, Rate, Raw, RequestOptions, as_bytes, as_json
from headgate._client import Client
from headgate.cache._transport import served_from_cache
from headgate.curl import AsyncCurlTransport
from headgate.testing import FakeTransport, instant_waits
from tests.cache._helpers import CloseCountingStorage, series_rules, stamped_ttl, stub_client
from tests.security._servers import serving
from tests.support.responses import RESPONSE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from hishel import AsyncSqliteStorage

    from headgate import Next
    from tests.security._servers import Answer, Seen

_CLIENT_TTL = 3600.0
_CALL_TTL = 99.0
_SHORT_TTL = 0.5
_GAP = 2.0
_REPEATS = 3
_SHARING_CLIENTS = 3


class _CountingTransport(httpx2.AsyncBaseTransport):
    """The network leg: counts the requests that reach it and records each one's extensions."""

    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.count = 0
        self.extensions: list[dict[str, object]] = []
        self._headers = headers

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.count += 1
        self.extensions.append(dict(request.extensions))
        return httpx2.Response(httpx2.codes.OK, json={"call": self.count}, headers=self._headers)


# When the cache is engaged.


async def test_a_client_without_a_cache_never_caches() -> None:
    """A client built without a ``cache`` sends every repeated GET and POST to the network."""
    base = _CountingTransport()
    client = stub_client(rate=Rate.per_second(2), transport=base)

    for _ in range(_REPEATS):
        await client.get("/series?id=A", expect=RESPONSE)
    assert base.count == _REPEATS
    for _ in range(_REPEATS):
        await client.post("/series", expect=RESPONSE)
    assert base.count == 2 * _REPEATS


# Hit and miss behavior and TTL threading, over real SQLite storage.


async def test_cache_hit_second_call_no_network(storage: AsyncSqliteStorage) -> None:
    """The second identical GET is served from the cache, without reaching the network, and is marked as a hit."""
    base = _CountingTransport()
    client = stub_client(
        transport=base,
        cache=HttpCache(**series_rules(), storage=storage, ttl=None),
    )

    r1 = await client.get("/series?id=A", expect=RESPONSE)
    assert base.count == 1
    assert not served_from_cache(r1)

    r2 = await client.get("/series?id=A", expect=RESPONSE)
    assert base.count == 1
    assert served_from_cache(r2)


async def _one_shot(item: str) -> AsyncIterator[bytes]:
    """Yield *item* as JSON once, as a one-shot upload does."""
    yield json.dumps(item).encode()


class _Cart:
    """A server whose every write to ``/series/items`` adds an item and answers 303 to ``/series/cart``."""

    def __init__(self) -> None:
        """Start with no items."""
        self.items: list[str] = []

    def write(self, request: httpx2.Request) -> httpx2.Response:
        """Add the item the write names, then send the caller to the cart."""
        self.items.append(request.url.params.get("item") or json.loads(request.read()))
        return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": "/series/cart"})

    def cart(self, _request: httpx2.Request) -> httpx2.Response:
        """List the items, as a response any GET may store."""
        return httpx2.Response(200, json=list(self.items))


async def _write(client: Client, method: str, item: str) -> object:
    """Write *item* with *method*: a POST's body as JSON or a one-shot stream, a DELETE's in the query."""
    if method == "POST":
        return await client.post("/series/items", expect=as_json, body=Json(item))
    if method == "POST-one-shot":
        return await client.post("/series/items", expect=as_json, body=Raw(_one_shot(item)))
    return await client.delete("/series/items", expect=as_json, params={"item": item})


@pytest.mark.parametrize("method", ["POST", "POST-one-shot", "DELETE"])
async def test_the_get_a_redirect_makes_of_a_write_is_fetched_fresh(method: str, storage: AsyncSqliteStorage) -> None:
    """Neither look up nor store the GET a 303 makes of an unsafe call: it reads what the write changed.

    A cache invalidates what an unsafe request may have changed (RFC 9111 section 4.4), so each write's own result comes
    from the server, not from an entry an earlier GET of the same URL stored. A DELETE has no body, so only its method
    keeps its redirect out of the cache.
    """
    cart = _Cart()
    fake = (
        FakeTransport()
        .reply(method.partition("-")[0], "/series/items", cart.write)
        .reply("GET", "/series/cart", cart.cart)
    )
    client = stub_client(transport=fake, cache=HttpCache(storage=storage, ttl=None))
    await client.get("/series/cart", expect=as_json)

    first = await _write(client, method, "A")
    second = await _write(client, method, "B")

    assert (first, second) == (["A"], ["A", "B"])
    assert [request.url.path for request in fake.calls].count("/series/cart") == len(("before", "A", "B"))


class _QueryAsGet:
    """A middleware that sends a QUERY as a GET with its body, for a search API that takes a GET with a body."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send *request* as a GET."""
        request.method = "GET"
        return await call_next(request)


async def test_a_query_a_middleware_sends_as_a_get_is_not_cached_by_its_url(storage: AsyncSqliteStorage) -> None:
    """Send a call given a body past the cache, whatever method a middleware sends it with: its URL is not its key."""
    fake = FakeTransport().reply("GET", "/series/search", lambda request: httpx2.Response(200, content=request.read()))
    client = Client(
        base_url="https://x",
        policy=CallPolicy(cache=HttpCache(storage=storage, ttl=None), rate=Rate.per_second(1000)),
        http=HttpOptions(transport=fake),
        middleware=(_QueryAsGet(),),
    )

    hits = [await client.query("/series/search", expect=as_bytes, body=Json({"q": q})) for q in ("apples", "oranges")]

    assert hits == [b'{"q":"apples"}', b'{"q":"oranges"}']


class _Passed(httpx2.AsyncByteStream):
    """A request body passed through as it is read, as a middleware counting what it sends wraps one, then *extra*."""

    def __init__(self, inner: httpx2.SyncByteStream | httpx2.AsyncByteStream, extra: bytes) -> None:
        """Pass *inner* through, then *extra*."""
        assert isinstance(inner, httpx2.AsyncByteStream)
        self._inner, self._extra = inner, extra

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            yield chunk
        if self._extra:
            yield self._extra


def _wrapped(extra: bytes = b"", headers: dict[str, str] | None = None) -> Callable[[httpx2.Request], None]:
    """Return a rewrite that wraps a request's body stream, adding *extra* bytes framed by *headers*."""

    def rewrite(request: httpx2.Request) -> None:
        request.headers.update(headers or {})
        request.stream = _Passed(request.stream, extra)

    return rewrite


def _in_memory(body: bytes) -> Callable[[httpx2.Request], None]:
    """Return a rewrite that gives a request *body* in memory, framed by no header."""

    def rewrite(request: httpx2.Request) -> None:
        request.stream = httpx2.ByteStream(body)

    return rewrite


class _Rewrites:
    """A middleware that rewrites every request it sends with *rewrite*."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, rewrite: Callable[[httpx2.Request], None]) -> None:
        """Rewrite each request with *rewrite*."""
        self._rewrite = rewrite

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send *request* rewritten."""
        self._rewrite(request)
        return await call_next(request)


@pytest.mark.parametrize(
    ("rewrite", "sends"),
    [
        pytest.param(_wrapped(), 1, id="empty-body-wrapped"),
        pytest.param(_wrapped(b"q=1", {"Transfer-Encoding": "chunked"}), 3, id="chunked-body"),
        pytest.param(_wrapped(b"q=1", {"Content-Length": "3"}), 3, id="sized-body"),
        pytest.param(_in_memory(b"q=1"), 3, id="unframed-body-in-memory"),
        pytest.param(_wrapped(b"q=1"), 3, id="unframed-body-in-a-stream"),
    ],
)
async def test_a_get_a_middleware_rewrites_is_cached_unless_it_carries_a_body(
    rewrite: Callable[[httpx2.Request], None], sends: int, storage: AsyncSqliteStorage
) -> None:
    """Cache a GET whose empty body a middleware wrapped, and keep one out that carries a body.

    A wrapped stream is no body by itself: a body is one a ``Content-Length`` above 0 or a ``Transfer-Encoding`` frames,
    or bytes the request holds, in memory or in a stream nothing frames, which the curl transport sends.
    """
    calls: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        return httpx2.Response(200, json={"n": len(calls)})

    client = Client(
        base_url="https://x",
        policy=CallPolicy(cache=HttpCache(storage=storage, ttl=None), rate=Rate.per_second(1000)),
        http=HttpOptions(transport=httpx2.MockTransport(answer)),
        middleware=(_Rewrites(rewrite),),
    )

    answers = [await client.get("/series", expect=as_json) for _ in range(3)]

    assert len(calls) == sends
    assert answers == [{"n": 1}] * 3 if sends == 1 else [{"n": n} for n in (1, 2, 3)]


async def test_a_get_whose_unframed_stream_curl_sends_is_not_cached(storage: AsyncSqliteStorage) -> None:
    """Keep a GET out of the cache when a middleware gives it a body in a stream that no header frames.

    httpx2's own transports send none of such a body (HTTP/1.1 refuses it, HTTP/2 drops it), but curl frames it itself
    and sends it whole: the answer to the first search was stored under the URL alone, and served to the second.
    """
    searches = iter((b"q=apples", b"q=oranges"))

    def search(request: httpx2.Request) -> None:
        request.stream = _Passed(request.stream, next(searches))

    def echo(seen: Seen) -> Answer:
        return 200, {}, b"found " + seen.body

    async with serving(echo) as server:
        client = Client(
            base_url=server.url("/"),
            policy=CallPolicy(cache=HttpCache(storage=storage, ttl=None), rate=Rate.per_second(1000)),
            http=HttpOptions(transport=AsyncCurlTransport(impersonate="chrome")),
            middleware=(_Rewrites(search),),
        )
        try:
            found = [await client.get("/search", expect=as_bytes) for _ in range(2)]
        finally:
            await client.aclose()

    assert found == [b"found q=apples", b"found q=oranges"]
    assert [seen.body for seen in server.requests] == [b"q=apples", b"q=oranges"]


class _Counted(httpx2.AsyncByteStream):
    """A request body of *chunks*, counting the chunks read, which reads afresh each time it is iterated."""

    def __init__(self, chunks: list[bytes]) -> None:
        """Yield *chunks* in order."""
        self.chunks, self.read = chunks, 0

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.read += 1
            yield chunk


class _ReadAtSend(httpx2.AsyncBaseTransport):
    """The network leg: records how many of *body*'s chunks were read before the send, and echoes what it is sent."""

    def __init__(self, body: _Counted, statuses: list[int]) -> None:
        """Answer each send with the next of *statuses*."""
        self._body, self._statuses = body, iter(statuses)
        self.read_at_send: list[int] = []
        self.sent: list[bytes] = []

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.read_at_send.append(self._body.read)
        self.sent.append(b"".join([chunk async for chunk in cast("httpx2.AsyncByteStream", request.stream)]))
        return httpx2.Response(next(self._statuses), content=self.sent[-1])


class _SetsOnce:
    """A middleware that gives the first request it sends *stream* as its body, framed by no header, and no other."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, stream: httpx2.AsyncByteStream) -> None:
        """Give *stream* once."""
        self._stream: httpx2.AsyncByteStream | None = stream

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send *request*, with the stream if it is the first."""
        if self._stream is not None:
            request.stream, self._stream = self._stream, None
        return await call_next(request)


async def test_an_unframed_stream_is_read_only_until_a_chunk_holds_bytes(storage: AsyncSqliteStorage) -> None:
    """Read a stream no header frames only up to its first chunk with bytes before the send, then send it whole.

    The cache read it whole, and held it in memory, to tell whether it held a body: a large upload sat in memory.
    """
    body = _Counted([b"", b"q=", b"1", b"&page=2"])
    network = _ReadAtSend(body, [200, 200])
    client = Client(
        base_url="https://x",
        policy=CallPolicy(cache=HttpCache(storage=storage, ttl=None), rate=Rate.per_second(1000)),
        http=HttpOptions(transport=network),
        middleware=(_Rewrites(lambda request: setattr(request, "stream", body)),),
    )

    answers = [await client.get("/search", expect=as_bytes) for _ in range(2)]

    assert answers == [b"q=1&page=2"] * 2
    assert network.read_at_send == [2, 6]


async def test_a_retry_resends_the_whole_of_an_unframed_stream(storage: AsyncSqliteStorage) -> None:
    """Re-send the whole body on a retry, the cache having read its head: a stream read again reads as it would.

    The layers above read the stream again, as they would with no cache: one that reads afresh is sent whole again, and
    never as the rest the first send left.
    """
    body = _Counted([b"", b"q=", b"1", b"&page=2"])
    network = _ReadAtSend(body, [503, 200])
    client = Client(
        base_url="https://x",
        policy=CallPolicy(cache=HttpCache(storage=storage, ttl=None), rate=Rate.per_second(1000)),
        http=HttpOptions(transport=network),
        middleware=(_SetsOnce(body),),
    )

    with instant_waits():
        answer = await client.get("/search", expect=as_bytes)

    assert answer == b"q=1&page=2"
    assert network.sent == [b"q=1&page=2"] * 2


class _QueryIntoBody:
    """A middleware that moves a GET's query into a body it adds, for a search API that takes a GET with a body."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send *request* with its query as a JSON body, and no query."""
        body = json.dumps(dict(request.url.params)).encode()
        moved = httpx2.Request(
            "GET",
            request.url.copy_with(query=None),
            headers=request.headers,
            content=body,
            extensions=request.extensions,
        )
        return await call_next(moved)


async def test_a_body_a_middleware_adds_to_a_get_keeps_it_out_of_the_cache(storage: AsyncSqliteStorage) -> None:
    """Neither look up nor store a request that reaches the cache with a body: its URL does not say what it asks."""
    fake = FakeTransport().reply("GET", "/series/search", lambda request: httpx2.Response(200, content=request.read()))
    client = Client(
        base_url="https://x",
        policy=CallPolicy(cache=HttpCache(storage=storage, ttl=None), rate=Rate.per_second(1000)),
        http=HttpOptions(transport=fake),
        middleware=(_QueryIntoBody(),),
    )

    hits = [await client.get("/series/search", expect=as_bytes, params={"q": q}) for q in ("apples", "oranges")]

    assert hits == [b'{"q": "apples"}', b'{"q": "oranges"}']


async def test_cache_miss_distinct_url_refetches(storage: AsyncSqliteStorage) -> None:
    """Distinct query params are distinct cache keys, so each reaches the network."""
    base = _CountingTransport()
    client = stub_client(
        transport=base,
        cache=HttpCache(**series_rules(), storage=storage, ttl=None),
    )

    urls = ("/series?id=A", "/series?id=B")
    for url in urls:
        await client.get(url, expect=RESPONSE)

    assert base.count == len(urls)


async def test_the_client_ttl_is_threaded_and_a_per_call_cache_ttl_wins(storage: AsyncSqliteStorage) -> None:
    """A client whose ``HttpCache`` has a ``ttl`` stamps it in hishel's ``caching`` extension on every request.

    The cache's rules, not the TTL, decide what is stored, and a per-call ``cache_ttl=`` wins over the client's.
    """
    base = _CountingTransport()
    client = stub_client(
        transport=base,
        cache=HttpCache(**series_rules(), storage=storage, ttl=_CLIENT_TTL),
    )
    # Read off the network transport, so this checks what the wire sees however the client drives httpx2.
    captured = base.extensions

    await client.get("/series?id=A", expect=RESPONSE)
    assert stamped_ttl(captured[-1]) == _CLIENT_TTL

    # An unmatched path still carries the TTL: the FilterPolicy, not a missing TTL, leaves it uncached.
    await client.get("/other/path", expect=RESPONSE)
    assert stamped_ttl(captured[-1]) == _CLIENT_TTL

    await client.get("/series?id=C", expect=RESPONSE, cache_ttl=_CALL_TTL)
    assert stamped_ttl(captured[-1]) == _CALL_TTL


async def _network_hits_for_two_gets(
    storage: AsyncSqliteStorage, *, client_ttl: float | None, gap: float, **call: Unpack[CallOptions]
) -> int:
    """Count how many of two GETs of one cacheable URL, *gap* seconds apart, reached the network.

    The clock hishel reads (``time.time``) is frozen and then shifted by *gap*, so no test sleeps. hishel's storage
    applies the TTL, comparing when it stored an entry plus the TTL it was stored with against that clock, so a TTL
    hidden from hishel (but still delivered to the network transport) would expire nothing.
    """
    base = _CountingTransport()
    client = stub_client(
        transport=base,
        cache=HttpCache(**series_rules(), storage=storage, ttl=client_ttl),
    )
    with time_machine.travel(datetime.now(UTC), tick=False) as clock:
        await client.get("/series?id=A", expect=RESPONSE, **call)
        clock.shift(gap)
        await client.get("/series?id=A", expect=RESPONSE, **call)
    return base.count


async def test_a_short_client_ttl_expires_the_entry(storage: AsyncSqliteStorage) -> None:
    """Hishel applies the client's TTL: past it, the entry is gone and the second GET goes back to the network."""
    hits = await _network_hits_for_two_gets(storage, client_ttl=_SHORT_TTL, gap=_GAP)

    assert hits == len(("first", "second"))


async def test_a_long_client_ttl_keeps_the_entry(storage: AsyncSqliteStorage) -> None:
    """Control for the test above: the same gap inside a long TTL is a hit, so the expiry above is the TTL's."""
    hits = await _network_hits_for_two_gets(storage, client_ttl=_CLIENT_TTL, gap=_GAP)

    assert hits == 1


async def test_a_per_call_cache_ttl_beats_the_client_ttl_inside_hishel(storage: AsyncSqliteStorage) -> None:
    """The per-call TTL wins where it matters, in the cache's expiry and not only on the request at the wire.

    It is on both calls because hishel judges an entry by the TTL it was stored with: the first call's.
    """
    hits = await _network_hits_for_two_gets(storage, client_ttl=_CLIENT_TTL, gap=_GAP, cache_ttl=_SHORT_TTL)

    assert hits == len(("first", "second"))


async def test_a_calls_cache_ttl_none_stores_without_a_limit(storage: AsyncSqliteStorage) -> None:
    """A call's ``cache_ttl=None`` is off, not "inherit": past the client's short TTL, the entry is still served."""
    hits = await _network_hits_for_two_gets(storage, client_ttl=_SHORT_TTL, gap=_GAP, cache_ttl=None)

    assert hits == 1


async def test_a_calls_cache_ttl_none_ignores_the_servers_max_age(storage: AsyncSqliteStorage) -> None:
    """The cache is TTL-only: an entry stored with no lifetime is served past the ``max-age`` its response gave."""
    base = _CountingTransport(headers={"Cache-Control": "max-age=1"})
    client = stub_client(transport=base, cache=HttpCache(**series_rules(), storage=storage, ttl=_SHORT_TTL))
    with time_machine.travel(datetime.now(UTC), tick=False) as clock:
        await client.get("/series?id=A", expect=RESPONSE, cache_ttl=None)
        clock.shift(_GAP)
        await client.get("/series?id=A", expect=RESPONSE, cache_ttl=None)

    assert base.count == 1


# A per-call cache_ttl= is forwarded by every verb that accepts one.

#: The client's HTTP verbs: a GET or HEAD takes a per-call ``cache_ttl``, and no other.
_VERBS = ("delete", "get", "head", "patch", "post", "put")


@pytest.mark.parametrize("verb", _VERBS)
def test_only_a_read_takes_a_cache_ttl(verb: str) -> None:
    """Take ``cache_ttl`` on a GET or HEAD, through its options, not on a verb with a body, which is never cached."""
    options = {"get": CallOptions, "head": CallOptions}.get(verb, RequestOptions)
    unpacked = Unpack[CallOptions] if options is CallOptions else Unpack[RequestOptions]
    assert inspect.signature(getattr(Client, verb)).parameters["options"].annotation == unpacked
    assert ("cache_ttl" in options.__optional_keys__) is (options is CallOptions)


@pytest.mark.parametrize("verb", ["get", "head"])
async def test_every_cached_verb_forwards_a_per_call_cache_ttl(verb: str, storage: AsyncSqliteStorage) -> None:
    """``cache_ttl=`` reaches the request the network sees (in hishel's ``caching`` extension) from a GET or HEAD."""
    base = _CountingTransport()
    client = stub_client(
        transport=base, cache=HttpCache(storage=storage, ttl=None, methods=("GET", "HEAD"), statuses=(201,))
    )

    await getattr(client, verb)("/thing", expect=RESPONSE, cache_ttl=_CALL_TTL)

    assert stamped_ttl(base.extensions[-1]) == _CALL_TTL


@pytest.mark.parametrize("verb", ["delete", "patch", "post", "put"])
async def test_a_verb_the_cache_never_stores_refuses_a_cache_ttl(verb: str, storage: AsyncSqliteStorage) -> None:
    """Refuse ``cache_ttl=`` on a verb no cache stores, which would set the lifetime of nothing, sending nothing."""
    base = _CountingTransport()
    client = stub_client(transport=base, cache=HttpCache(storage=storage, ttl=None))

    message = rf"^{verb}\(\) got an unexpected keyword argument 'cache_ttl': a cache stores only GETs and HEADs"
    with pytest.raises(TypeError, match=message):
        await getattr(client, verb)("/thing", expect=RESPONSE, **cast("dict[str, Any]", {"cache_ttl": _CALL_TTL}))
    assert not base.extensions


# A shared storage serves every client on it, and outlives them.


async def test_clients_share_one_storage_and_closing_them_never_closes_it() -> None:
    """A response one client stores is a hit for another on the same storage, and closing them all leaves it open.

    hishel's ``AsyncCacheTransport.aclose()`` closes its storage; ``ResilientCacheTransport.aclose()`` does not, or the
    first client's ``aclose()`` would close the storage under the rest. Whoever created the storage closes it.
    """
    shared = CloseCountingStorage(connection=await anysqlite.connect(":memory:"))
    network = _CountingTransport()
    try:
        clients = [
            stub_client(
                rate=Rate.per_second(2),
                transport=network,
                cache=HttpCache(**series_rules(), storage=shared, ttl=None),
            )
            for _ in range(_SHARING_CLIENTS)
        ]
        for client in clients:
            await client.get("/series?id=A", expect=RESPONSE)
        assert network.count == 1, "the first client stored it, and every other client hit it"

        for client in clients:
            await client.aclose()
        assert shared.closes == 0
        assert await shared.get_entries("nonexistent-key") == [], "the storage is still usable"
    finally:
        await shared.close()
    assert shared.closes == 1
