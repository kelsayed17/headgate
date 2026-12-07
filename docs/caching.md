# Caching

A client caches when its policy says so: `CallPolicy(cache=HttpCache(...))`. The cache is
[hishel](https://hishel.com)'s, made safe to share between credentials and to fail. It sits below the retry layer and
above the rate budget, so a hit returns before any retry and spends no rate turn.

<!-- docs-test: run -->
```python
from hishel import AsyncSqliteStorage

from headgate import CallPolicy, HttpCache

cache = HttpCache(
    storage=AsyncSqliteStorage(database_path="api-cache.db"),  # yours to close; many clients may share it
    paths=("/series", "/releases"),  # the GETs it keeps, and only their 200s
    ttl=3600,
)
policy = CallPolicy(cache=cache)
```

`AsyncSqliteStorage` needs `anysqlite`, which a plain `pip install headgate` does not bring: install
`pip install 'headgate[cache]'` (it pulls `hishel[async]`). `AsyncRedisStorage` needs `hishel[redis]`.

## What is stored, and for how long

`HttpCache(*, storage, ttl, partition=Partition.CREDENTIAL, methods=frozenset({"GET"}), paths=None,
statuses=frozenset({200}))`:

- **What is stored**: a request whose method is in `methods` (`{"GET"}` by default) and whose path matches one of
  `paths` (every path by default), answered with a status in `statuses` (`{200}` by default). It is stored **even past a `no-store`**, which is the point for a provider that sends no cache
  headers, or wrong ones. An empty collection, which would store nothing, raises `ValueError`: write `cache=None` for no cache. Each is a collection:
  a bare `str` (`methods="GET"`), a number or a one-shot iterator raises `TypeError`, and so does `None` for
  `methods` or `statuses`, whose defaults are values: leave them out, or turn the cache off with `cache=None`.
  `paths=None` is the path filter off.
- **`paths` takes whole segments or patterns.** A string is one or more whole path segments, matched as a `Route`
  matches, so `"series"` keeps `/v1/series/GDP` but not `/v1/timeseries`. A compiled pattern is searched for in the
  path, for what segments cannot say, such as a file name's prefix or extension:
  `paths=[re.compile(r"/fut_fin_txt_\d{4}\.zip$")]`. Neither looks at the query string. A fragment that names no
  segment, or a pattern that matches an empty path, would match every path, and raises `ValueError`. So does a
  fragment that holds a `?` or a `#`, as a `Route` does, since a path is matched without its query (write `"search"`
  for `"search?kind=full"`; a `?` escaped inside a segment is `%3F`, which is taken), and one another fragment there
  covers, which adds nothing, since a request is cached when any of them matches: a repeat, or `"/a/b"` beside `"/a"`,
  which matches every path it does, whichever comes first.
- **`methods` names `GET` and `HEAD` only**, in any case of ASCII letters: `"get"` is `"GET"`, and a letter outside
  ASCII is not upper-cased, as `stream(method=)` folds one. An entry is keyed by its URL, so two POSTs with different
  bodies would share one; any other method raises `ValueError`, and one no client sends (a typo such as `"GTE"`) says
  so, naming the methods a client sends. A POST is never cached, and neither is any request with
  a body:
  `get()`, `head()` and a GET or HEAD `stream()` take no `body=`, and a call given one goes straight to the network,
  never looked up or stored, on every hop and whatever method a middleware sends it with. Nor is any hop of a call
  whose method is unsafe (a POST, PUT, PATCH or DELETE, with a body or without): the GET a 303 makes of it reads what
  the write changed, which a cache invalidates (RFC 9111 section 4.4), so it is fetched fresh. Nor is any request that
  reaches the cache with a body, whoever wrote it: one it is framed as carrying (a `Content-Length` above 0, or a
  `Transfer-Encoding`), or bytes it holds, in memory or in a stream nothing frames, such as a body a middleware adds to
  a GET the call sent without one, is part of what the request asks, which its URL does not say. Such a stream is read
  to tell, up to its first chunk that holds bytes, and sent on from there as it arrives, since the curl transport
  sends what it holds where httpx2's own send none of it. A
  stream a middleware wraps around a GET's empty body, to count what it sends, holds no bytes, so that GET is cached as
  any is.
- **`statuses` names 2xx statuses other than 206 only.** hishel stores no other response, and a 206 holds part of a
  body; any other status raises `ValueError`, rather than being accepted and never stored.
- **A request the three do not name is sent straight past hishel**: never looked up, never stored. A cache shows
  them as it holds them, `methods` and `statuses` as frozensets (`"get"` upper-cased) and `paths` as a tuple.
- **`Vary` is honored, and `Accept` always counts.** An entry answers only a request whose `Accept`, and whose
  headers named in the response's `Vary`, match the ones it was stored with, compared as keyed digests (see below), so
  a JSON and a CSV of one URL are two entries. A response that could never be matched is not stored: one with
  `Vary: *`, and, under `Partition.SHARED`, one varying on a header the cache never stores (`Authorization`, a cookie,
  a declared credential) that the request sent. Nor does such an entry answer a request that sends that header. Under
  the default credential partition such a header's value already keeps entries apart, so those responses are stored.
  `Accept` is never such a credential: no auth or middleware may declare it.
- **Stored on accept.** A response the rules allow is written to storage only once the call's `expect=` reader has
  accepted it. A call whose reader raises stores nothing, so the cache never serves an answer the client refused:
  a refusal inside a 200 that a reader's `refuse` catches, an undecodable body, an undeclared status. A
  declared non-2xx (`Expect(...).on(404, ...)`) is never stored, since `statuses` names 2xx only. A write that fails
  never fails the call, which keeps its answer; it is counted as a degradation when the storage raises it (see
  [storage faults](#storage-faults)), or when it is still running at the call's deadline, which bounds it. Until then,
  hishel's `caching` report on the response says `stored: False`.
- **A `stream()` is never buffered.** It is served from a hit, but a miss goes up as it arrives and is not stored. A
  POST, a request with a `Range`, or any request the rules do not name, goes to the network unread and unshared.
- **`ttl`** is the client's default lifetime in seconds; a call's `cache_ttl=` overrides it. It is required, since an
  entry is stored past a `no-store` and never revalidated: `ttl=None`, written out, keeps entries with no expiry, and
  a cache that names no `ttl=` raises `TypeError`. A lifetime must be a positive finite number: anything else raises
  before the call is sent, and so does a `cache_ttl=` on a call that is not cached, which would set the lifetime of
  nothing: on a client without a cache, under a route with `cache=None`, or for a method or path the cache's rules
  leave out (a POST, say).
- **TTL, not revalidation.** An entry is served until its lifetime ends and is never revalidated with the origin. For
  revalidation, use [conditional reads](#conditional-reads).
- **A lifetime runs on real time.** hishel's storage stamps each entry with the system clock, not the client's timing,
  so `TestClock.advance()` does not expire an entry. A test of expiry moves the system clock, with time-machine's
  `travel()` (`time_machine.travel(time.time() + 3600, tick=False)` around the second call), or waits out a short
  `ttl`.
- The body is held up to the call's `max_response_bytes=`, else `HttpOptions.max_response_bytes`, and a body past it
  raises `ResponseTooLargeError` as it would uncached. A body past the cap is not stored. An entry is checked against
  the cap of the call that reads it, so one stored for a call that raised its cap is refused to a call that did not.

## Partitions

**An entry is visible only to requests made with the same credential** (`Partition.CREDENTIAL`, the default), so clients
with different keys can share one storage. The partition is an HMAC-SHA256, under a key drawn at random once per
process, of the auth's class and `credential_identity()`, of any other credential the request carries (what a
[middleware](configuration.md#middleware) declares in `credential_headers` and `credential_params`, a caller's own
`Authorization`, a cookie, an `api_key` in the URL), and of every header set in `HttpOptions(headers=...)` or by a
view (`with_options(headers=...)`), whatever it is, since a static key, or one tenant's, is often configured there. A call that sends the auth's own header or parameter itself
(`headers={"Authorization": ...}` beside a `BearerAuth`), which the auth then leaves alone, is partitioned by the value
it sent too. A key a call sends in a header nothing declares and neither the client nor its view sets (one call's `X-Api-Key`) is
not part of the partition: declare it in an auth, or have the response name it in `Vary`. A middleware that stamps
one credential on every request in a form that changes each time (a signature under one key) implements
`credential_identity()` too, returning that credential's secret material, and is then partitioned by it, as an auth
is. The client reads it once, as it is built, so it names that one credential: a middleware whose credential differs
by caller (each tenant's key, read from a `ContextVar`) leaves `credential_identity()` out, and is partitioned by the
value it stamps on each request. Labels can be neither reversed nor compared across processes, and every header a
stored request keeps is a digest under the same per-process key, `Accept` included, which every lookup compares, so
no entry in a persistent storage is found again after a restart: each expires by its TTL. Processes forked from one
that had imported headgate share its key, though, so they find each other's entries: of a credential told by its
value (a static key) whenever their clients were built, unguarded or with the default guard; and of an auth that is
its own identity (a `CachedTokenAuth` or a `SigningAuth`, by default) only when that identity was drawn before the
fork, which a client with a cache built on it does (and, for a `CachedTokenAuth`, any use of it, `seed()` included).

A `CachedTokenAuth` partitions by the long-lived credential, not the short-lived token, so a refresh keeps its entries.
By default each instance is its own identity; override `credential_identity()` to return the credential's secret
material (it is hashed, never stored) so two instances holding it share entries. See [auth](auth.md#cachedtokenauth).

`HttpCache(partition=Partition.SHARED)` is the opt-in for public data: every client on the storage sees every entry,
whatever its credential, in this process or one forked from it (no entry is found by another process, see below). One
thing still keeps entries apart there: a query parameter with a well-known secret name that the auth does not declare,
by its value, since `/config?key=theme` and `?key=locale` are different resources.

Under either partition, a client that refuses private hosts (`SecurityOptions(block_private_hosts=True)`) has entries
of its own, so it is never served what a client allowed private hosts fetched from an internal address on the same
storage. Guarded clients share entries when their guards are one: given the same `check=` and `resolver=` objects,
over transports that alike pin each connection to the addresses the guard vetted or alike do not (a custom
`HttpOptions(transport=...)` looks a name up again after the guard's look). A method of a Python class counts as its
object and its function, so `resolver=dns.resolve` given to two clients is one resolver; two equal but separate
objects (two `functools.partial` built alike, or a C extension's method read twice) keep apart, so build each once and
pass that object to every client. A check or a resolver that takes no weak reference (a slotted object, or a method
of one) gets entries of its own, shared with no other client. The default guard (the default check and resolver) has
one label for each pinning, so processes forked from one that had imported headgate share its entries whenever their
clients were built; any other guard's label is drawn at random where its first client is built, so they share its
entries only when that was before the fork. Processes started apart share no entry.

## Credentials are never stored

hishel persists the request with each entry, so it is handed a view of the request without `Authorization`,
`Proxy-Authorization`, `Cookie`, every header and query parameter the auth or a middleware declares, every well-known
secret query parameter, and the URL's userinfo. The rest of the query is kept as the request sends it, byte for byte,
and a dropped parameter that keeps entries apart does so by its value as sent, so two requests that differ only in an
escape that is not UTF-8 (`q=r%E9sum%E9` and `q=r%EAsum%EA`, or two binary tokens) are never one entry. Every other
header is stored as a keyed digest of its value, so a key in a header nothing declares (a client-wide one, a call's
own) is not stored either, while a response's `Vary` still matches only requests with the same values. The digest key
is per process too, and every lookup compares `Accept`, so no entry is found again after a restart. The real request
goes to the network unchanged. A response's `Set-Cookie` is never stored either; the request that fetched it still
receives it.

## Identical requests share one download

hishel has no request coalescing, so an identical GET arriving while the first is still being fetched would miss too.
headgate makes it wait and gives it a copy of the first one's response (a hit, a miss or a degraded fetch). Identical
means the same URL, every header but a tracer's (OpenTelemetry's `traceparent`, say), the same timeouts, the same
retry policy and the same cache lifetime; the timeouts compared are the ones the call asked for, including value-changing middleware overrides, not the ones its deadline cut, so calls with different
time left can still share. A timeout in a known phase is not passed on only when the first request's deadline shortened
that phase: each waiting request then fetches its own. If a timeout does not identify its phase, any deadline-shortened
phase still triggers that handoff. Other network failures fail every waiting request from the one attempt, each with
its own copy of the error, and each caller's retry layer then retries (and shares again). Only the request that fetched
counts toward the [breaker](breaker.md). A body past the size cap is not held, so each waiting request fetches its own.
POSTs, streams and GETs the rules do not name are never shared, and a hedge never waits on its own call's first send.

## Storage faults

A storage that fails (a full disk, an unreachable Redis) never fails a call that would otherwise succeed: the request
is redone on the network and reported as a `CacheChecked` event with outcome `degraded`. A write that fails after the
call accepted the network's answer, or that outlasts the call's deadline, is dropped and reported as a second
`CacheChecked` on that call, with outcome `unstored`: after its `miss`, or its `coalesced` when it waited on the
download and was the first to accept it (an entry is written once). Count the `degraded` and `unstored` outcomes in an
[observer](observability.md) to watch a cache's health: each names its call. Nothing a caller can see repeats the backend's message, which can carry a DSN and its password; only the
exception's type is named. Anything else raised inside hishel is a bug and propagates.

hishel 2's own storages (`AsyncSqliteStorage`, `AsyncRedisStorage`) catch most of their faults themselves: a failed read
is a miss and a failed write leaves the response uncached, each logged through the `hishel` logger with its traceback.
Those never reach headgate, so a `degraded` or `unstored` outcome reports only a fault a storage raises, such as one of
your own storage's. Route or silence the `hishel` logger if a backend's message must not reach your logs.

The storage is never closed by a client: one storage may serve many clients, so whoever created it closes it.

## What the cache means for the rest of the stack

- A hit spends no rate turn and is neither a success nor a failure for the breaker. Admission is still decided before
  the fetch, so an open breaker refuses a call the cache could have answered.
- Every request the cache answers emits `CacheChecked` with outcome `hit`, `miss`, `coalesced` (it waited on an
  identical request's download) or `degraded`, and a call whose accepted answer could not be stored emits a second
  one, `unstored`.
- The cache reads the body of a GET its rules name itself, below the retry layer, so a body that drops while it
  arrives is a failed attempt, and the retry layer sends the GET again. Without a cache the body is read once the
  retry layer has handed up the response, so the same drop fails the call with `TransportError` (`retryable`, but sent
  once). A stream's body, and one the rules do not name, go up as they arrive, and fail as without a cache.

## Conditional reads

The caller-driven alternative to a cache: keep the `Validator` (`ETag`, `Last-Modified`) of what you hold and send it
back. The call sends `If-None-Match` / `If-Modified-Since` and returns `Fresh(value, validator)` for a new
representation, or `NotModified(validator)` for a 304. headgate stores nothing; the representation is yours.

<!-- docs-test: run -->
```python
from headgate import Client
from headgate.cache import Fresh, NotModified, Validator, conditional
from headgate.msgspec import reader


async def refresh(client: Client, held: Series, validator: Validator | None) -> tuple[Series, Validator]:
    result = await client.get("series/GDP", expect=conditional(reader(Series), validator=validator))
    match result:
        case Fresh(value=series, validator=new):
            return series, new
        case NotModified(validator=same):
            return held, same
```

Without a validator (the first read) no precondition is sent and the result is always `Fresh`. A precondition the call
sets in `headers=` wins. Behind an `HttpCache`, a conditional call the cache can answer comes back `Fresh` with
the stored body, without asking the origin.
