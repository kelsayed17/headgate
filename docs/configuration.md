# Configuration

```text
Client(
    *,
    base_url: str,
    auth: Auth | None = None,
    policy: CallPolicy = CallPolicy(),
    http: HttpOptions = HttpOptions(),
    observers: Sequence[Observer] = (),
    middleware: Sequence[Middleware] = (),
)
```

An SDK fixes these where it builds its `Client` and exposes only what its callers should choose (a key, a region,
observers). It holds the client rather than inheriting from it (`Client` is final, and subclassing it raises
`TypeError`), and forwards `async with` and `aclose()` to it:

<!-- docs-test: run -->
```python
from typing import Self

from headgate import BearerAuth, CallPolicy, Client, Rate


class GitHub:
    def __init__(self, token: str) -> None:
        self._http = Client(
            base_url="https://api.github.com", policy=CallPolicy(rate=Rate.per_second(10)), auth=BearerAuth(token)
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()
```

A `ClientError` the client raises names who failed as its `source`, `[api.github.com] ...`: for a failure of the call,
the host of its `base_url`, with its port when that is not the scheme's default; for a failure of the auth's own work,
the auth's class name ([errors](errors.md)).

Every option object is a frozen dataclass that takes its fields by keyword and validates when it is built, so a bad
value fails where it is written, and freezes the collections it is given. Change one with `dataclasses.replace`. Two
take positions too: a `Rate` its requests and its period, `Rate(10, 1.0)` (or `Rate.per_second(10)`), and a `Route`
its fragment, first, `Route("/exports", deadline=300.0)`. A `Route` is a plain value, not a dataclass: change one with
`copy.replace(route, fragment=..., deadline=...)`, which checks the copy as a new route is checked. Each copies,
deep-copies and pickles; a shared `RateBudget`, `RetryBudget` or `BreakerRegistry` one holds stays shared, and refuses
pickling. `Timeouts.DEFAULT` is fixed: assigning it, which would change every client the process builds after, raises
`AttributeError`; set a client's own with `CallPolicy(timeout=Timeouts(...))`.

- **`base_url`**: the API root. A relative path in a call is joined onto it (a trailing `/` is added if missing), and
  its origin is the one credentials are sent to. It is an `http` or `https` URL with a host and nothing after its path:
  one without a scheme (`"api.example.com"`), with a query or a fragment (a key there would have every path appended
  to it: use `QueryParamAuth` or `params=`), or with a user or password (use an `Auth`) raises `ValueError`.
- **`auth`**: a `headgate.Auth`, usually one of headgate's. See [auth](auth.md). A plain `httpx2.Auth`, which declares
  nothing it stamps, and an upstream `httpx` object raise `TypeError`.
- **`observers`**: receive the client's [events](observability.md#events).
- **`middleware`**: per-attempt hooks; see [middleware](#middleware). They are parts of the stack, not settings of how a
  request is sent, so they are the client's own rather than `HttpOptions` fields.

### Threads and event loops

A `Client` belongs to one event loop: its connection pool and the cache's coalescing of identical requests are asyncio
objects bound to the loop that first uses them. Build one client per event loop, so one per thread that runs a loop of
its own, and close it before its loop closes. What clients on several loops and threads share is their budgets: a
`RateBudget`, a [`RetryBudget`](retries.md) and a [`BreakerRegistry`](breaker.md) keep their state under a
`threading.Lock`, so one object given to every client paces, caps the retries of, and opens breakers for all of them
together. This holds on free-threaded Python (3.14t) as on the default build. A `CachedTokenAuth` may be given to
clients on several loops too: its token is shared, and it keeps one mint lock per event loop, so the calls of each loop
wait for one mint while the loops mint apart.

## CallPolicy

What the stack does with every call; `CallOptions` override it per call, a view's per view, a `Route` per path.

| Field | Default | |
| --- | --- | --- |
| `rate` | `None` | a `Rate`, from which the client builds a budget of its own, or a `RateBudget` it shares with every client given the same instance; `None` paces nothing but the server's pauses. See [rate budgets](rate-budgets.md) |
| `retry` | `RetryPolicy()` | how a call is re-sent, or `None` to send every call once; see [retries](retries.md) |
| `timeout` | `Timeouts()` | per-phase timeouts, every phase unset (`None`, as the policy's `repr` shows); a phase left unset takes its default from `Timeouts.DEFAULT` (connect 10 s, read 30 s, write 10 s, pool 15 s), `math.inf` is no limit, and a phase set longer than `deadline` is refused |
| `deadline` | `60.0` | seconds the whole call may take, or `None`; see [deadlines](deadlines.md) |
| `breaker` | `BreakerPolicy()` | the per-origin breaker, or `None`; see [breaker](breaker.md) |
| `cache` | `None` | an `HttpCache`; see [caching](caching.md) |
| `idempotency` | `None` | `IdempotencyKeys()` stamps a key on every POST and PATCH; see [retries](retries.md#idempotency-keys) |
| `routes` | `()` | `Route(fragment, retry=..., timeout=..., deadline=..., rate=..., cache=...)`: the per-path rules, first match wins |

A `Route` changes an endpoint's retry policy, timeouts, deadline, rate or caching in configuration, so the endpoint method stays
one line:

<!-- docs-test: run -->
```python
from headgate import CallPolicy, Rate, Route, Timeouts

policy = CallPolicy(
    routes=(
        Route("/charges", retry=None),  # sent once
        Route("/reports", deadline=300.0, rate=Rate.per_minute(6)),  # a long deadline and a lane of its own
        Route("/exports", timeout=Timeouts(read=120.0), deadline=600.0),  # a slow read
        Route("/live", cache=None),  # never cached
    )
)
```

`Route(fragment, /, **options)` takes `RouteOptions`. An option left out takes the policy's (for `rate`, the client's
budget), and `None` turns off one that can be off: `retry=None` sends once, `deadline=None` sets no deadline,
`rate=None` paces nothing of the route's own, and `cache=None` keeps the paths out of the cache. A route's `timeout=`
sets the phases it names, under a view's and a call's own, and may be no longer than the deadline its paths run under;
it cannot be off, so `timeout=None` raises `TypeError`, as a call's does ([`None` is off](#none-is-off)). The first route whose fragment a
call's path holds is the call's route, whole; two routes never combine. A call's own options, and its view's, win
over its route's. An unknown option, or a value of the wrong kind (`retry=False`), raises `TypeError`. A fragment is
path segments alone: one holding a `?` or a `#` (`Route("search?kind=full")`) matches no call's path, and raises
`ValueError` (a `?` escaped inside a segment is `%3F`). So does a route no call could take, since one before it
matches every path it does: a repeat, or `Route("/exports/big")` after `Route("/exports")`; put the longer fragment
first.

## HttpOptions

How requests are sent and responses read.

| Field | Default | |
| --- | --- | --- |
| `transport` | `None` | a custom network transport (a test double, `headgate.curl.AsyncCurlTransport`), which the client closes when it closes: a curl transport other clients share, when the last of them closes, and a client built on a closed one raises `ValueError`; the default is an HTTP/2 `httpx2.AsyncHTTPTransport` |
| `headers` | `{}` | sent on every request to `base_url`'s origin and the `trusted_origins`; any other origin gets only `User-Agent`, `Content-Type`, the `Accept` headers and the ones that frame the request among them ([security](security.md)); any header the call implies or sets wins a clash (see [precedence](#precedence)); each named once, and none the auth sets |
| `follow_redirects` | `True` | the client's default; a call can override it |
| `max_redirects` | `5` | the hop limit, auth-flow hops included |
| `max_response_bytes` | 32 MiB | the cap on a buffered body, counted after decompression; a call's own `max_response_bytes=` replaces it for that call; `stream()` is uncapped |
| `response_check` | `None` | a check of every final response; requires `follow_redirects=False` |
| `security` | `SecurityOptions()` | where requests and credentials may go: see below |
| `ssl_context` | `None` | TLS for the default transport: a private CA, mutual TLS, pinning |
| `limits` | 10 connections, 5 kept alive | the default transport's pool |
| `proxy` | `None` | an `http`, `https` or `socks5` proxy URL for the default transport |
| `user_agent` | `None` | your product token, sent before headgate's |
| `cookies` | `False` | `True` keeps httpx2's cookie jar; by default no cookie is stored or sent back. `Client()` raises `ValueError` for an auth that stamps a cookie beside the jar, which sets one first, unless its own `skips` tells them apart |
| `request_id_headers` | `x-request-id`, `request-id`, `x-amzn-requestid`, `x-ms-request-id`, `cf-ray` | where `request_id` is read from |

`SecurityOptions`, passed as `HttpOptions(security=SecurityOptions(...))`, groups the settings that decide where
requests and credentials may go:

| Field | Default | |
| --- | --- | --- |
| `trusted_origins` | `frozenset()` | origins besides `base_url`'s that may receive credentials |
| `block_private_hosts` | `False` | `True` turns on the SSRF guard |
| `resolver` | `None` | how the SSRF guard resolves names; only with the guard on |
| `check` | `forbidden_reason` | which addresses the SSRF guard refuses; one of your own only with the guard on |

`ssl_context`, `limits` and `proxy` configure the default transport, so passing any of them with `transport=` is a
`ValueError`; a custom transport owns its own TLS, pool and proxy. The SSRF guard cannot be combined with `proxy=`.

A custom transport is an `httpx2.AsyncBaseTransport` whose `handle_async_request` returns what the client awaits: an
`async def`'s coroutine, or the coroutine a plain `def` hands back from another transport (one it wraps, or
`super().handle_async_request(request)`). It answers with a response whose stream is an `httpx2.AsyncByteStream`, as
one built with `content=`, `text=` or `json=` is. A call that returns a response itself, from a `def` that answers at
once, and a response over a sync stream (`httpx2.SyncByteStream`) each raise `TypeError` naming the transport, at the
call: how it is written cannot tell, since a plain `def` may return a coroutine. It raises a network failure as one of
httpx2's exceptions (`httpx2.ConnectError`, `httpx2.ReadTimeout`, any `httpx2.TransportError`) or an `OSError`, which
the retry policy judges and the client raises as `TransportError`. Anything else fails the call as it is, so a
transport that wraps another HTTP library raises httpx2's exception for that library's own
(`httpx2.RemoteProtocolError` for aiohttp's `ServerDisconnectedError`, say).

The default pool (10 connections) sustains about 33 requests a second at 300 ms each; a client budgeted above that
passes wider `limits=httpx2.Limits(...)`.

### The curl transport

`pip install 'headgate[curl]'` adds `headgate.curl.AsyncCurlTransport`, which sends through `curl_cffi` with a
browser's TLS fingerprint, for hosts behind CDNs that refuse other clients:

<!-- docs-test: run -->
```python
from headgate import HttpOptions
from headgate.curl import AsyncCurlTransport

http = HttpOptions(transport=AsyncCurlTransport(impersonate="chrome"))
```

It behaves like a native httpx2 transport wherever the stack can tell: it reads no proxy from the environment, keeps no
cookie, follows no redirect (headgate's hooks see every hop), maps curl's error codes onto httpx2's exceptions so the
retry rules apply, and aborts the transfer when a response is closed early, so the size cap holds. It decompresses
bodies itself, so its responses carry no `Content-Encoding`. The SSRF guard pins it as it pins the default transport:
curl is handed the addresses the guard vetted, and never looks a name up itself (see [security](security.md)).

It is final: a subclass raises `TypeError`. A change to each request (a header, a log line) belongs in a
[middleware](#middleware), which runs on every attempt. A transport of your own that wraps it and sends through it
works, but the guard does not pin a wrapper: it vets each hop before it is sent, as for any custom transport, and curl
then looks the name up itself, unless a guarded client built on the curl transport itself bound it to its guard:
every request sent through it is then vetted and pinned by that guard, a wrapper's included.

## Middleware

A middleware sees, and may change, every **attempt** of a request: it runs inside the retry layer, once per send, in
the order given, the first outermost. It calls `call_next(request)` to continue or returns a response of its own:

<!-- docs-test: run -->
```python
import uuid

import httpx2

from headgate import Next


class AttemptId:
    # What it stamps as a credential: none, so nothing is withheld from another origin.
    credential_headers = frozenset[str]()
    credential_params = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        request.headers["X-Attempt-Id"] = uuid.uuid4().hex
        return await call_next(request)
```

A middleware is a class like this one: its `__call__` is a coroutine function, and it declares what it stamps in two
class attributes (or properties). `Client()` refuses one whose `__call__` is not async, since it awaits the response a
middleware returns. A response a middleware returns of its own is judged as the network's would be: a 503 from a
middleware that answers for a host in maintenance is retried under the call's policy, through the middleware again,
and raises as the network's 503 would once the retries are spent.

What a middleware returns must be a response. One that returns anything else, `None` from a forgotten `return`, the
unawaited `call_next(request)` or a task running it, raises `TypeError` naming it, and the request is not sent again;
so does a response of its own whose body is a sync stream (`content=` given an iterator, or an
`httpx2.SyncByteStream`), which the client cannot read without blocking: build it with `content=` bytes, `text=` or
`json=`, or over an `httpx2.AsyncByteStream`, as a custom transport builds its own.
A response `call_next` returned that the middleware does not return (it asked again, answered with its own, returned
nothing or raised) is closed once the middleware has returned, giving back its connection and its
[`max_in_flight`](rate-budgets.md#rates-and-budgets) slot. When the middleware returns a streamed body of its own
making (one that counts, logs or decompresses the body it was sent), the responses it dropped are closed with that one
instead, since it may still read from them. The one it returns is left open and unread. One that comes back after the
middleware returned, to a `call_next` it left running in a task or one the body it returned makes as it is read (to
resume a download whose connection dropped, with a `Range` request), is closed with the response the middleware
returned, which may read it, or as it arrives once that one is closed. Only that body may begin a `call_next` once
the middleware has returned, within a read or its close (to release a lease): from the task doing it, or from tasks
that read or close starts and awaits (two ranges fetched at once with `asyncio.gather` or a `TaskGroup`). One begun
anywhere else, in a task the middleware left running or one that outlived the read it was started in (a shadow copy of
the request), raises `RuntimeError` naming the middleware, before anything is sent, since no retry policy decided on
that send and a POST would reach the server twice. Await every `call_next` before returning, and send a request of the
middleware's own through a client of its own. A middleware that asks again under a budget with a single slot closes the
first response itself (`await response.aclose()`) before it does, or the second send waits for that slot until the
call's deadline.

A signature that must be fresh on every attempt (a timestamp, a nonce) belongs in a
[`SigningAuth`](auth.md#signingauth) passed as the client's `auth=`, not in a middleware: it signs each attempt inside
the retry layer too, after the last middleware and the rate-limit wait, and the class refuses a signer that declares
nothing it stamps.

<!-- docs-test: run -->
```python
import hashlib
import hmac
from typing import ClassVar, override

import httpx2

from headgate import SigningAuth


class HmacSigner(SigningAuth):
    # What it stamps: withheld from any hop to an origin other than base_url's and the trusted ones.
    credential_headers: ClassVar = frozenset({"X-Timestamp", "X-Signature"})

    def __init__(self, secret: bytes) -> None:
        self._secret = secret

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        stamp = str(int(now))
        payload = b"\n".join((request.method.encode(), request.url.raw_path, stamp.encode(), request.content))
        request.headers["X-Timestamp"] = stamp
        request.headers["X-Signature"] = hmac.new(self._secret, payload, hashlib.sha256).hexdigest()
```

A middleware runs inside the transport stack, below the [credential guard](security.md#credentials-stay-on-your-origin)
the client runs as a request hook, so the guard runs again below the last middleware. The headers and query parameters a
middleware declares in `credential_headers` and `credential_params` are removed there from any hop not addressed to
`base_url`'s origin or a trusted one, a cross-origin redirect hop included, and the parameters are
[redacted](security.md#redaction) from every URL headgate shows. Both are required, each a `frozenset` of
names, empty when the middleware stamps none, as a class attribute or a property; the client raises `TypeError` for a
middleware that lacks either, for one whose names are all one character long (`frozenset("X-Api-Key")` is eight
letters: write `frozenset({"X-Api-Key"})`), and for a class given in place of an instance. It raises `ValueError` for
one that declares `User-Agent`, `Content-Type`, an `Accept` header or one that frames the request (`Host`,
`Content-Length`). A function is held to the same checks: an `async def` that carries both declarations as attributes
is a middleware, and a plain `def` is refused, for lacking them or, given them, for not being async.
`request.content` is available for a buffered body; a streamed body is not readable there. A middleware that replaces
the request (`call_next(httpx2.Request(...))`) builds the new one with `extensions=request.extensions`, since the call's
state rides there and the layers below read it: the cache keeps each view's entries apart by its headers and leaves a
`Route(cache=None)` call uncached, the credential guard keeps a view's and a call's own `headers=` off an origin it
does not trust, the breaker counts the attempt's failure, a `SigningAuth` signs it, `call_view()` finds its call, and
the call's timeouts hold. `call_next` refuses a request without them, a new one or its own with `request.extensions`
replaced or cleared, with `TypeError` naming the middleware, before anything is sent. A request of the middleware's
own, beside the call's (a token refresh, a JWKS fetch), goes through a client of its own, not `call_next`: without the
call's extensions `call_next` refuses it, and with them it would be sent as part of the call, under the call's
deadline and as part of its attempt. A `SigningAuth` signs a copy of the request below the last middleware, so no
middleware sees the signature, and it reads the body to sign it, so a stream a middleware wraps (upload progress) is
read whole before it is sent; since the attempt it signed is then the replacement, not the request the client made,
its one re-send on a 401 is lost. A stream's reads after its head go by the call's own timeout on the request the
client made, so on a replacement they keep the timeout the call's deadline cut: change the request in place to keep
them. A middleware may send to another host, and the [SSRF guard](security.md#the-ssrf-guard) vets that host as it
vets the hop's own: the default and curl transports where they connect, any other transport below the last
middleware.

The two declarations are the `headgate.security.CredentialCarrier` protocol, and one that also gives a
`credential_identity()` is a `headgate.security.CredentialStamper`; implement either from `headgate.security`, never
from a private module. A client with a cache partitions by that identity, read once, as the client is built, so it
names the one credential the middleware stamps on every request: a middleware whose credential differs by caller
leaves it out (see [partitions](caching.md#partitions)). An auth subclasses [`headgate.Auth`](auth.md#your-own-auth).

A middleware reads its call through `headgate.call_view(request)`, a `headgate.events.CallView` taken when asked: its
`call`, the call's `CallInfo` (method, URL, absolute URL and `template`, the same record events carry), its `attempt` (1 on the first send,
2 on the first retry or hedge) and the seconds `remaining` before its deadline, or `None` without one. It returns
`None` for a request no client call built. An auth flow's [own request](auth.md#requests-of-the-flows-own), a request a
`CachedTokenAuth`'s `mint` yields included, goes through the middleware too, as every request the client sends does,
and its view is that request's own: its `call` names the request's method and URL, with no template, its `attempt`
counts the request's sends, and `remaining` is `None`, though the request's timeouts are still cut to what the call's
deadline leaves. No observer sees an event for it: its time is part of the call's.

<!-- docs-test: run -->
```python
import httpx2

from headgate import Next, call_view


class TracesFirstReportSends:
    credential_headers = frozenset[str]()
    credential_params = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        view = call_view(request)
        if view is not None and view.call.template == "reports/{report_id}" and view.attempt == 1:
            request.headers["X-Trace-Report"] = "1"
        return await call_next(request)
```

## Per-call options

Every verb, `get`, `post`, `query`, `put`, `patch`, `delete` and `head`, has the same signature, `expect=` included: a HEAD read
for its status alone is `head(url, expect=nothing)`. An option left out takes the view's, the route's or the client's;
`None` turns off an option that can be off, and one that cannot refuses it ([`None` is off](#none-is-off)):

<!-- docs-test: check -->
```python
from headgate import RetryPolicy, Timeouts

await client.get(
    url,  # a literal, a t-string (escaped, and the call's route) or an absolute httpx2.URL (sent as it is)
    expect=reader_or_expect,
    retry=RetryPolicy(attempts=5),  # replaces the view's, the route's or the client's; None: send once
    follow_redirects=False,  # a 3xx raises as itself; True follows it
    cache_ttl=60.0,  # a cached response's lifetime, over HttpCache.ttl; None: no limit; refused if not cached
    params={"q": "gdp"},  # a list or tuple value repeats the key
    headers={"Accept-Language": "en"},
    timeout=Timeouts(read=5.0),  # the phases it sets replace the view's or the client's
    deadline=10.0,  # seconds for this call, or None for none
    max_response_bytes=256 * 1024 * 1024,  # this call's body cap, over HttpOptions.max_response_bytes
)
```

plus, on a verb with a body, `body=` (a `Body`: what a flavor's `writer` wrote, `Json`, `Form`, `Multipart` or `Raw`,
see [request bodies](streaming.md#request-bodies)) and `idempotency_key=` (see
[idempotency keys](retries.md#idempotency-keys)), but no `cache_ttl=`: a cache stores only GETs and HEADs, so the type
checker refuses a lifetime on a POST, PUT, PATCH, DELETE or QUERY. A GET or a HEAD takes no `idempotency_key=`: it is
safe, so sending it again changes nothing, and a key means nothing on it, so `get()` and `head()` refuse it with
`TypeError`, as the type checker does, and so do `events()` and a GET or HEAD `stream()`. `stream()` takes the same
options without `expect=`, `cache_ttl=` and `max_response_bytes=`, and `paginate()` takes `pager=` (which reads its
pages), `max_pages=`, `on_limit=` and the same options but the body and the key, applied to each page; a walk of POSTs
takes `payload=` ([Walks of POSTs](pagination.md#walks-of-posts)).

A `params=` value is a `str`, `int`, `float`, `bool` or `None`; an `Enum` member, sent as its value (a `str` or an
`int`); a `UUID` or a `Decimal`, sent as its text; a `date`, `datetime` or `time`, sent in ISO 8601
(`2026-01-02T03:04:00+00:00`); or a list or tuple of them, which repeats the key. `Form` and `Multipart` fields take the
same values, and a `Multipart` field takes `bytes` too, sent as they are. Any other value raises `TypeError` naming the
parameter, before anything is sent (a `Form` or `Multipart` when it is built): a mapping, a set, `bytes`, a dataclass or
a model, whose text would be its Python `repr`, and a list or tuple inside a list or tuple. Encode such a value into
text first, with `json.dumps` or the API's own format.

A URL with a query of its own keeps it as written, less each parameter whose name `params=` gives too, and `params=`
follow it, encoded as httpx2 encodes them: `get("items?limit=5&status=open", expect=..., params={"limit": 10})` sends
`items?status=open&limit=10`. A name `params=` give with no values, `params={"tag": []}`, drops the URL's own `tag`
and sends none; to keep the URL's, leave the name out of `params=`. A name is compared decoded (`li%6Dit` is `limit`,
and a `+` a space), and nothing else in the URL's query is decoded or encoded again, so a percent-escape that is not
UTF-8 (`q=r%E9sum%E9`), a name with no value (`?uploads`) and a `;` go out as the URL has them. Without `params=`, or
with `params={}`, the URL goes out as written. A `QueryParamAuth` adds its parameters after the query the same way, and the credential
guard takes a declared one off a request to another origin the same way, so neither changes the rest of the query.
The guard compares a name exactly, case included, after decoding it: `api%5Fkey` is `api_key`, but `APIKEY` is not
`apiKey`, so a link to another origin that echoes the key under another case carries it there, and that origin's own
`Signature` stays on a link when an auth declares `signature`.

`cache_ttl=None` removes headgate's lifetime only: the cache is TTL-only and never reads a response's own cache headers,
so an entry stored with `cache_ttl=None` is served until its storage evicts it, past any `Cache-Control: max-age` and
even past `no-store`, as an entry of `HttpCache(ttl=None)` is.

### `None` is off

An option left out inherits: it takes the view's, the route's or the client's. `None` is never "inherit". It is a value
only of an option that can be off, which it turns off, and the type checker takes it there alone:

- `retry=None` sends once, `deadline=None` sets no deadline, `cache_ttl=None` sets no lifetime limit, `params=None`
  adds no query parameters of the call's own and `body=None` sends no body;
- `headers=`, `timeout=`, `follow_redirects=`, `max_response_bytes=` and `idempotency_key=` cannot be off, so each
  refuses `None` with a `TypeError` saying what it takes and to leave it out to inherit. A phase with no limit is one
  set to `math.inf` (`Timeouts(read=math.inf)`), redirects are not followed with `follow_redirects=False`, and a call
  left without `idempotency_key=` takes the fresh key `IdempotencyKeys()` gives a POST or PATCH, or none.

The client-wide settings keep the rule. `CallPolicy`'s `rate=`, `retry=`, `deadline=`, `breaker=`, `cache=` and
`idempotency=`, a `Route`'s `retry=`, `deadline=`, `rate=` and `cache=`, a view's `deadline=` and `retry=`,
`HttpCache(ttl=)`, `RetryPolicy`'s `budget=` (no cap) and `hedge=` (no hedging), and `HttpOptions(response_check=)`
(no check) take `None` as off. These cannot be off, and refuse `None` where they are written with the `TypeError` a
call's option raises, what it takes and what leaving it out does there:

- `CallPolicy`'s `timeout=` (leave it out to take `Timeouts.DEFAULT`) and `routes=`, and a `Route`'s and a view's
  options that a call's twin refuses it for, which say what a call's say;
- `HttpOptions`' `headers=`, `follow_redirects=`, `max_redirects=`, `max_response_bytes=` (leave it out to cap a body
  at 32 MiB), `security=`, `limits=`, `cookies=` and `request_id_headers=`;
- `RetryPolicy`'s `attempts=`, `methods=`, `statuses=`, `backoff=`, `max_retry_after=`, `respect_should_retry=` and
  `min_attempt_time=`;
- `IdempotencyKeys`' `header=` and `factory=`, and `SecurityOptions`' `trusted_origins=`, `block_private_hosts=` and
  `check=`.

Any other setting that cannot be off (a `Backoff`'s, a `Hedge`'s, a `BreakerPolicy`'s) refuses `None` too, as a value
of the wrong kind, saying what it takes. Two kinds of `None` are outside the rule. Inside a `Timeouts`, a phase left `None` is one it does
not set, which takes the layer beneath's: `Timeouts(read=None)` is `Timeouts()`. And a setting whose default is `None`
takes `None` as that default, never as anything turned off: `HttpOptions`' `transport=None` is the default HTTP/2
transport, `ssl_context=None` verifies TLS as httpx2 does by default (verification is never off), `proxy=None` sends
through no proxy, and `user_agent=None` sends headgate's product token alone; `SecurityOptions(resolver=None)` resolves
a name with the event loop.

### Typed options

The options are typed, so a wrapper can forward them with every key checked. `CallOptions` is the TypedDict of a
read's options, all that `get()`, `head()` and `paginate()` take; `RequestOptions` is a body verb's (`CallOptions`
less `cache_ttl`, plus the body and `idempotency_key`); `headgate.streaming.StreamOptions` is what `stream()` takes for
a method with a body, POST, PUT, PATCH, DELETE or QUERY (`RequestOptions` less `max_response_bytes`);
`headgate.streaming.EventOptions` is what `events()` and a GET or HEAD `stream()` take (`StreamOptions` less the body
and `idempotency_key`); and `ViewOptions` is what `with_options()` takes.
`CallUrl` is what a verb takes as its URL: a path, joined onto `base_url`, or an absolute http or https URL, given as a
literal `str`, a t-string or an absolute `httpx2.URL`. A computed `str` is a type error under a checker that enforces
`LiteralString` (ty, pyright), and is sent as written at runtime, since only a t-string is escaped, so a path built from
values is a t-string, `t"items/{item_id}"`, each value escaped into its own segment; a pre-built fragment goes in as
`{fragment:raw}`, and a nested t-string splices as structure (`t"{API_PREFIX}/items"`), see
[security](security.md#paths-built-from-values). A URL with a scheme and no host (`mailto:ops@api.example`, or
`ops:cancel`, whose first segment holds a `:`), or a host and no scheme (`//cdn.example/x`), is neither, and httpx2
would join it onto `base_url` less its scheme or its host, so it raises `ValueError` naming it before anything is sent:
a literal path whose first segment holds a `:` is written after `./`, `"./ops:cancel"`. A t-string's scheme is its
literal text's alone, so a value never makes one: `t"{operation}:cancel"` is a path whatever `operation` holds. A
wrapper typed on them forwards the URL and every option at once:

<!-- docs-test: run -->
```python
from typing import Unpack

from headgate import CallOptions, CallUrl, Client


class Catalog:
    def __init__(self, http: Client) -> None:
        self._http = http

    async def fetch(self, url: CallUrl, **options: Unpack[CallOptions]) -> Series:
        return await self._http.get(url, expect=SERIES, **options)
```

Each is closed, so a misspelled keyword is a type error, and the client refuses one at runtime too, with a `TypeError`
naming it, before anything is sent. `Method` is the literal type of the seven verbs, which `stream(method=...)` takes.
`query()` sends the QUERY method: safe and idempotent like a GET, with a `body=` like a POST. A GET or HEAD takes no
`body=`, which would have no meaning there and is not part of the cache's key: `get(url, body=...)` raises `TypeError`
pointing to `query()`. It is retried and hedged
as an idempotent request is, and never cached.

### Views

`client.with_options(headers=..., timeout=..., deadline=..., retry=..., follow_redirects=...)` returns a view: the same
client with other defaults for its calls. A view's `retry=None` sends each of its calls once; a call that should not
take the view's defaults is made on the client. It shares everything that makes calls cooperate: the connection pool
and transport stack (so the rate budget and the retry budget), the breakers, the auth and its cached token, and the
observers. Options left out keep the client's; a view of a view layers on the outer view.

<!-- docs-test: check -->
```python
from headgate import Timeouts

patient = client.with_options(timeout=Timeouts(read=120.0), deadline=600.0)
report = await patient.get(t"reports/{report_id}", expect=REPORT)
```

**The client it came from owns the pool**: closing a view, or leaving its `async with` block, closes nothing, and a view
stops working once that client is closed.

### Precedence

For the deadline and the retry policy, the most specific setting wins: the call's own, then the view's, then the first
matching `Route`'s, then the policy's. Headers merge the same way: the call's `headers=` over the view's, then the
headers the call's declarations imply (its body's `Content-Type`, its `Expect`'s `accept=` and `headers=`), then the
client's `HttpOptions.headers`. A call's `idempotency_key=` wins the same way: it is sent in place of the key's header
in a view's or the client's headers, and given beside that header in the call's own `headers=`, two spellings of one
key, it raises `ValueError`. A call policy switched off with `policy_disabled()` overrides them all (see
[testing](testing.md#switching-the-policy-off)).

Headers merge by name, so each set of defaults (`HttpOptions(headers=)`, a view's, an `Expect`'s and a
`StaticHeaderAuth`'s) names a header once: one named twice, by two lines of an `httpx2.Headers` or by keys that differ
only in case, raises `ValueError` where it is given. Give its values in one string, `"; "` between a cookie's pairs
(`{"Cookie": "a=1; b=2"}`) and `", "` between a list header's values. A call's own `headers=` is sent line by line, as
httpx2 sends it.

Every header given as an option (those four, a call's own `headers=`, and `IdempotencyKeys(header=)`) is one a request
can carry: a name that is not an HTTP token (letters, digits and ``!#$%&'*+-.^_`|~``, so no space, colon or line
break), and a value holding CR, LF or NUL, or a `str` value with a character outside ASCII, raise `ValueError` where
they are given, naming the option and the header, not the value. A transport that writes headers as given, as curl
does, would end the header at the line break and send the rest as another, and httpx2 writes a `str` value as ASCII,
so one outside it failed every call that sent it, with the value in the error: encode such a value as the API asks,
percent-encoded say. A call's `headers=` given as an `httpx2.Headers` sends its bytes as given, so a value the API
takes as raw bytes (UTF-8, say) goes there; default headers are kept as text, and refuse one. The same holds for
`BearerAuth(token=)`, `StaticHeaderAuth`, `HttpOptions(user_agent=)` and the keys `IdempotencyKeys(factory=)` makes. A
`CachedTokenAuth` drops a minted token its `attach` cannot send, and fails the call, and the calls waiting on that
mint, as an unusable token response; a `sign` that writes such a value fails the call with `ValueError`.

A header the client's auth sets (one it declares in `credential_headers`) cannot be a default: `HttpOptions(headers=)`
or a view's `headers=` naming one raises `ValueError` where it is given. Every request would carry it before the auth
ran, and the auth takes a request that already carries one of its headers as the caller's own credential, so it would
never send its own (and a 401 would never be re-sent). A call that signs or authenticates itself sets the header on its
own `headers=`, which the auth leaves alone.
