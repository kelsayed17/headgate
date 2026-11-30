# Circuit breaker

When an origin is down, every call to it spends a connect timeout, a retry sequence and the caller's patience, and adds
load to whatever is trying to recover. A circuit breaker notices the failures, refuses calls to that origin at once for
a while, then lets one call through to test whether it has recovered.

## Behavior

Each origin (`scheme://host:port`) has a breaker with three states:

- **closed**: calls pass. `failure_threshold` (default 5) **consecutive** origin failures open it; any success resets
  the count, so an origin failing half its calls never trips.
- **open**: calls are refused without being sent, as `CircuitOpenError` (a `TransportError`) with `retry_after` set to
  the cooldown left. After `recovery_timeout` seconds (default 60) the next call becomes the probe.
- **half-open**: exactly one call, the probe, is let through; its outcome closes or re-opens the breaker. Other calls
  meanwhile are refused with `retry_after=None`, since the probe's outcome decides. The probe keeps its own retries, so
  its whole retry sequence is the one recovery test. A `stream()` probe is settled at its response head, so a
  long-lived stream does not hold the origin half-open while its body is read.

A call admitted before the breaker opened records nothing when it finishes, even after the probe has closed the breaker
again, and its retries are refused: its outcome belongs to the outage the breaker already counted.

The breaker spans the send **and the body read**, so a connection that dies mid-body is a failure of the fetch. A
retry sequence counts once, however many attempts it made, and the retry layer stops re-sending as soon as the breaker
opens. A cached response is not sent, but admission is decided before the cache is asked, so an open breaker refuses a
call the cache could have answered.

## What counts

Only what the origin itself showed:

| Counts as a failure | Records nothing |
| --- | --- |
| a 5xx the call fetched itself, retryable or not: a 501 or 505, which the retry policy does not re-send, still means the origin could not serve the request | a 429: the origin is up and asked us to slow down, which the rate budget handles |
| a network failure or timeout, in the send or the body read, the call's deadline cutting off an attempt on the network included, when the call first went to the network with at least half its deadline left | our own side's failures: an unencodable header, an unsupported scheme, an invalid URL, our pool running out of connections |
| | a redirect loop past `max_redirects`: the origin answered every hop, and the loop is one URL's configuration, as a 4xx is |
| | a failure on an auth flow's [own request](auth.md#requests-of-the-flows-own), a mint's hop included, to another origin than the call's (that is the token host's failure): one to the call's own origin counts as the call's send would |
| | an exception an auth flow's own code raises, an `OSError` or an httpx2 error on a request the flow did not send (a vendor library's): it is the flow's, not the origin's. A body that drops while the flow reads the call's answer is the call's, and counts |
| | a cache hit, a stored 5xx, or an outcome shared from another identical request's fetch |
| | a call its caller cancelled, a deadline passing before the request reached the network, a body over the size cap, a refused SSRF destination |
| | a response a middleware answered itself, without sending the request, and a network error raised before the attempt reached the network: a middleware's own `httpx2.ConnectError`, a `SigningAuth.sign` that raises `OSError`, the SSRF guard's failed lookup of the call's own host over a custom transport |
| | an exception a `stream()` block's own code raises, even an `OSError` or an httpx2 error: it is the caller's, not the origin's |

Every other response is a success: a 4xx says the origin is answering.

A call that ends on its deadline while an attempt is on the network, waiting for the head or partway through the body,
**does** count, as a timeout: an origin that hangs is failing, and it is the deadline's timer, not httpx2's own
timeout, that ends such a call (each attempt's timeouts are cut to the time left, but httpx2 starts each phase's clock
later). A deadline that passes before the attempt reached the network (in a rate-budget wait, a middleware or a token
mint), while the auth waits for or makes a token mint (a re-mint after a 401 included), or while an auth flow's own
code runs or its own request is in flight, records nothing, as does a
caller cancelling the call itself, with `asyncio.timeout` or `wait_for` around it. So does a deadline cutting off a
call whose first send went out with less than half of it left, the rest spent on the client's own side (a rate-budget
turn, a middleware, a token mint): the origin was given the lesser part of the deadline, so the cut says too little
about it, and calls queued on a paced budget, each sent with a sliver of its deadline, would otherwise open the breaker
against an origin that answers them all in time. Once the call has gone to the network, the time its attempts take
there, a retry's and a hedge's included, is the origin's: a retry cut off by the deadline after the first attempt
timed out counts. The wait a 429 asks for is not, as a 429 records nothing: the send after it counts as the call's
first.

## Sharing and keying

Breakers live in a `BreakerRegistry`. A client given a `BreakerPolicy` builds one of its own from it, so its failures
open no other client's breakers; there is no process-wide registry. Clients that should pool their failures against an
upstream, so that two clients of it cannot each spend a full quota of failures, are given one registry in its place, as
clients share a `RateBudget` in place of a `Rate`: `breaker=BreakerRegistry(policy)`. A registry keys a breaker by
origin and builds every breaker with its own policy, so every breaker it holds trips as each client sharing it expects.

<!-- docs-test: run -->
```python
from headgate import BreakerPolicy, CallPolicy
from headgate.breaker import BreakerRegistry

critical = BreakerRegistry(BreakerPolicy(failure_threshold=3, recovery_timeout=30.0), max_hosts=256)
policy = CallPolicy(breaker=critical)
no_breaker = CallPolicy(breaker=None)
```

A registry is thread-safe (clients on different event loops and threads can share it) and bounded: past `max_hosts`
breakers (default 1024) it drops the least recently used closed one, or, when every breaker is open or half-open, the
least recently used of all. `CallPolicy(breaker=None)` turns the breaker off; such a client never reads a registry,
so it is not refused by a breaker a client sharing one opened.

## Watching it

Every transition a call causes is a `BreakerChanged` event (origin, previous and new state, failure count, and the
call); a state is a `BreakerState`, a string enum of `closed`, `open` and `half_open`.
`headgate.health.breaker_snapshots(registry)` returns a snapshot per origin of the registry you pass (the one your
clients share), with `refusing` and `failures` alongside `state`: an open breaker whose cooldown has elapsed still
reads open until a call takes the probe, so `refusing` is what says whether a call made now would be turned away, and
`failures` counts the consecutive failures since the last success, a failed probe included. It is the one reader of a
registry's breakers, which a registry itself does not hand out. Each key is the origin in canonical form,
`scheme://host[:port]`, with the host lower-cased and the scheme's default port left out, so a client on
`https://API.example:443/v1` is under `"https://api.example"`; an origin no client has called yet is absent, so read
one with `breaker_snapshots(registry).get("https://api.example")`. See [observability](observability.md).

In tests, no breaker state crosses between tests, since each client keeps its own;
`headgate.testing.breakers_of(client)` returns the registry a client's breakers live in. See [testing](testing.md).
