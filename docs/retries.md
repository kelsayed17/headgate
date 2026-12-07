# Retries

A retry that repeats a write the server already processed charges a card twice; a retry storm turns a brief outage into
a long one. headgate's retry layer re-sends a request only when that is **safe** (the request was not processed, or
repeating it is harmless) and **worthwhile** (the failure is transient, the budget allows it, the deadline leaves time,
and the origin's breaker is not refusing).

Configure it once with `CallPolicy(retry=RetryPolicy(...))`; override it for a call with `retry=RetryPolicy(...)`,
turn it off with `retry=None`, or set it per route with `Route(fragment, retry=...)`.

<!-- docs-test: run -->
```python
from headgate import CallPolicy, RetryPolicy
from headgate.retry import Backoff, Hedge, RetryShare

policy = CallPolicy(
    retry=RetryPolicy(
        attempts=4,
        backoff=Backoff(factor=0.25, max_wait=8.0),
        budget=RetryShare(ratio=0.1),
        hedge=Hedge(after=0.8),
    )
)
```

| `RetryPolicy` field | Default | Meaning |
| --- | --- | --- |
| `attempts` | `3` | sends per request, the first included (`1` never retries); hedges count |
| `methods` | `GET HEAD PUT DELETE QUERY` | the methods treated as idempotent |
| `statuses` | `408 425 429 500 502 503 504` | the statuses that are retryable failures |
| `backoff` | `Backoff(factor=0.5, max_wait=5.0)` | the wait when the response names none |
| `max_retry_after` | `30.0` | the longest `Retry-After` that is waited |
| `budget` | `RetryShare(ratio=0.2, min_per_second=10, window=10)` | the share of traffic retries may add; a shared `RetryBudget`; or `None` |
| `respect_should_retry` | `True` | follow a server's `x-should-retry: true` or `false` |
| `hedge` | `None` | an opt-in `Hedge` for slow idempotent requests |
| `min_attempt_time` | `0.05` | the least time left before the deadline that a retry, a hedge or a wait starts with |

`retry=None` sends once, on the policy, a route, a view or a call: it is `RetryPolicy(attempts=1)`.
`headgate.retry.RETRY_STATUSES` is the default `statuses`, to extend rather than restate:
`RetryPolicy(statuses=RETRY_STATUSES | {520})`. `methods` and `statuses` are frozensets: a bare `str`
(`methods="GET"`, which would name the methods `G`, `E` and `T`) or a number raises `TypeError`. Each method is one a
client sends (`headgate.Method`: `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD` and `QUERY`), in any case of ASCII
letters, and held upper-cased; any other (`"GTE"`, `"OPTIONS"`) would never match, and raises `ValueError`. RFC 9110
calls `OPTIONS` idempotent too, but no verb sends it, so the default leaves it out. Each status is a failure to re-send
after, a 4xx or a 5xx, or `202`, which an API that polls answers while its job runs and asks to be sent again. Any
other 2xx, a 1xx or a 3xx answers the call, so re-sending it would send every call it answers again, and raises
`ValueError`: `statuses={200}` sent each successful GET three times.

## What is re-sent

Each attempt's result is classified, in this order:

1. **An answer** (any status not in `statuses`, unless the server says `x-should-retry: true` on an error status) is
   returned.
2. **A failure re-sending cannot cure** is never re-sent: a local mistake (`LocalProtocolError`, such as a header
   value that cannot be encoded; `UnsupportedProtocol`; `InvalidURL`), and a redirect chain past `max_redirects`
   (`TooManyRedirects`), which the same request follows the same way again.
3. **The server's word** decides when it sends `x-should-retry: true` or `false` with an error status (400 and up). On
   a success or a redirect the header is ignored: an answer is never sent again.
4. **Not processed** is retryable for every method: a `425 Too Early` (RFC 8470), and an HTTP/2 stream the server
   reset with `REFUSED_STREAM` (RFC 9113). A GOAWAY covering streams the server never started is retried inside the
   connection pool, below this layer.
5. **An idempotent method** (`methods`) or **a request carrying an idempotency key** is retryable.
6. **Anything else** (a POST or PATCH without a key) is retryable only when **nothing of it was written**. That is a
   recorded fact, not a guess: a layer directly above the network tracks, per attempt, whether a connection was
   obtained and how many request bytes went out. A `ConnectError`, `ConnectTimeout` or `PoolTimeout` before the write
   began is safe; a `ReadTimeout` after the body was sent is not. A custom transport that reports no progress is judged
   by the exception's type instead.

A request whose body is a one-shot stream (`Raw` of an async iterable, or a `Multipart` upload of a file that is neither
a regular file nor in memory, such as a pipe) is never sent twice; the error notes why. That holds below the retry
layer too: when an HTTP/2 server's GOAWAY moves the request to a new connection, the body refuses a second read and the
call raises `TransportError` rather than sending it empty. Give `Raw` a factory instead to keep it retryable (see
[streaming](streaming.md#request-bodies)). A redirect that turns the call into a GET (a 303, say) sends that GET with no
body, so it is re-sent, and a 307 answering it followed, as for any GET.

The retry policy applies to each request the client sends: a followed redirect's hop, and an auth flow's
[own request](auth.md#requests-of-the-flows-own), a [`CachedTokenAuth`](auth.md#cachedtokenauth)'s mint hop included,
each run their own sequence of attempts. Each hop is re-sent by its own
method and body, so the GET a 303 makes of a POST is re-sent as a GET; the error the call raises still judges the
POST (see [below](#what-retryable-means)).

## Backoff

Between attempts the layer waits `factor · 2^n · jitter` before retry *n* (full jitter: `jitter` is a uniform draw in
`[0, 1)`), capped at `max_wait`. With the defaults that is up to 1 s before the first retry and up to 2 s before the
second; *n* counts retries only, so a hedge sent beside an attempt does not lengthen the wait. The draw comes from the
client's `Timing.random`, by default the operating system's generator rather than `random`, so an application that
seeds `random` does not synchronize its processes' retries; a test pins it with `TestClock(random=...)`. A failed
response is read (a bounded head of its body) and closed before the wait, so no connection is held through it.

## Retry-After

A 429's or 503's `retry-after-ms` or `Retry-After` (whole or fractional seconds, or an HTTP-date, measured from the
response's own `Date` so a skewed local clock does not change it) replaces the backoff
and is waited **exactly**, not capped by `max_wait`, when it is at most `max_retry_after`. A longer one is not waited:
the call stops and raises `RateLimitError` (429) or `UpstreamStatusError` with `retry_after` set (and `retryable` as
[below](#what-retryable-means)), so the caller can reschedule. The [rate budget](rate-budgets.md#server-feedback) reads
the same header the same way, so the retry's wait and the budget's pause end together (up to the budget's one-hour
cap on a pause, which only a `max_retry_after` past an hour can exceed).

## The retry budget

Retries may add at most `ratio` of the first attempts made over the last `window` seconds, plus a floor of
`min_per_second · window` so a quiet client can still retry: with the defaults, 20% plus 10 a second. Hedges spend the
same budget. A client keeps one budget per distinct `RetryShare`, shared by every call it makes, by its
`with_options` views and by every route that names an equal share, so once traffic is above the floor a failing
upstream sees about 1.2 times its normal load from a client, not three times. A call that finds the budget spent raises
its last failure with the note `retry budget exhausted`. A retry or hedge that is never sent (the breaker
opened or the deadline came during the wait, the rate budget could not send it in time, or it or the call was
cancelled before the rate budget let it out) gives its share back. `budget=None` removes the cap.

A `RetryShare` is a value, as a `Rate` is: two clients given equal shares keep a budget each. To cap the retries of
several clients together, as a `RateBudget` paces them together, build one live `RetryBudget` from the share and give
each client the same object:

<!-- docs-test: run -->
```python
from headgate import CallPolicy, RetryPolicy
from headgate.retry import RetryBudget, RetryShare

shared = RetryBudget(RetryShare(ratio=0.1))  # its window runs on the current timing, as TestClock.install() sets it
policy = CallPolicy(retry=RetryPolicy(budget=shared))  # every client built with it spends one budget
```

Its `repr` shows the share and what the window holds now (`RetryBudget(RetryShare(...), retries=3, firsts=40)`).
Clients on different event loops and threads can share one: its window is plain counts under a `threading.Lock`.

## Deadlines and the breaker

Each attempt's connect, read, write and pool timeouts are cut to the time left before the call's
[deadline](deadlines.md). No retry or hedge, and no wait before one, starts with less than `min_attempt_time` left: the
call raises its last failure with the note `deadline exhausted` instead of sleeping past the deadline. A request's first
attempt has no failure to raise instead, so it is sent with whatever time is left, a redirect's hop or an auth flow's
own request (a token mint's hop) included; the deadline still ends it.

The retry layer checks the origin's [circuit breaker](breaker.md) before every retry and after every wait, and stops
with the note `circuit opened` once it refuses. A whole retry sequence counts once toward the breaker.

## Hedging

A hedge sends a second copy of a slow idempotent request instead of waiting for it to time out. With
`RetryPolicy(hedge=Hedge(after=0.5, max_extra=1))`, a request that has not answered after 0.5 s is sent again beside
the first; the first answer wins, and the other send is cancelled and its response closed. A retryable failure from
one send leaves the others running, its body read (a bounded head) and its connection and rate-budget slot released
meanwhile; no hedge starts once an answer is in. Hedges count as attempts, spend the retry budget, respect the deadline and the
breaker, and appear in events (`RetryScheduled` with reason `hedge`) and in the history (`attempt 2/3 (hedge): ...`).

Only `methods` are hedged, and only with an in-memory body (an `EncodedBody`, `Json`, `Form` or `Raw` bytes): a hedge
sends a copy of it, and a streamed or multipart body is sent once, unhedged. A policy whose `methods` include POST or
PATCH refuses a hedge when it is constructed.

## Idempotency keys

A POST is safe to retry once the server can recognize a re-send. `CallPolicy(idempotency=IdempotencyKeys())`
stamps a fresh key on every POST and PATCH, under `Idempotency-Key` by default (`IdempotencyKeys(header=...,
factory=...)` changes either). A call can pass its own with `idempotency_key=`, sent in place of the fresh key and of
the key's header in a view's or the client's headers, and a key set in the call's `headers=` is kept. Both at once,
`idempotency_key=` beside the key's header in the call's `headers=`, raise `ValueError` naming both: one was dropped.
Every method but a GET and a HEAD takes one (a POST, PUT, PATCH, DELETE or QUERY, a verb's or a stream's); a GET or a
HEAD is safe, so a key means nothing on it, and `idempotency_key=` there raises `TypeError` naming the method, as it
does on `events()` and a walk.
An empty or blank key is no key: `idempotency_key=` or a factory giving one raises `ValueError`, and one in `headers=`
does not make the request retryable. A factory returns the key as a `str`; anything else raises `TypeError`.
The key is stamped once per call, before the retry layer, so every attempt carries the same one, and a keyed request is
retried like an idempotent one. A key `IdempotencyKeys()` makes keeps that call's own retries safe, and no more: a
later call is given another, so a call's error counts a key as making it [retryable](#what-retryable-means) only when
you gave it, with `idempotency_key=` or the policy's header in `headers=`. To reschedule a keyed write, give the call a
key of your own and pass the same key again.

## What `retryable` means

`ClientError.retryable` has one meaning on every error: sending the call again later could succeed, and is safe as the
call stands (its method is idempotent, it carries an idempotency key you gave it, or none of its sends may have been
processed). For a status or a network failure, that is the retry policy's own verdict on the outcome that ended the
call, by the rules above, judged as the call: by its own method, and by its key only when you gave it, since a call you
reschedule is given a fresh key of the policy's. So a surviving 503 on a GET is retryable, while a 501 or 505 (outside
`statuses`), a 503 the server marked `x-should-retry: false`, a 503 on a POST without a key of yours (one
`IdempotencyKeys()` keyed and re-sent included), and a redirect loop are not. A POST without a key of yours stays
retryable while no send of it may have been processed: each wrote nothing, was answered 425 or refused as an HTTP/2
stream, or was answered with what no server sends once it took a request (a 401, which an auth answers by sending the
request again, or a 307 or 308, which asks for it elsewhere), or never left (a redirect's hop whose host the SSRF
guard's lookup could not resolve). Once one may have been, the POST stays not retryable whatever a later send proves.
Past a redirect, the call is judged, not its last hop: a failure of the GET a 303 made of a POST is retryable only as
the POST would be. The message of a surviving 429 or 5xx says what the policy made of it: it calls the status
`transient` when the policy counts it as a failure to retry (`transient 503 for GET orders`), and `upstream` when it
does not (`upstream 501 for GET orders`). When a policy that allows more than one send did not re-send a transient
status because of the call's method, the message says so in the policy's terms (`transient 503 for POST orders, not
re-sent: the retry policy re-sends a POST only with an idempotency key`), as it does for a PUT the policy's `methods`
leave out. It adds nothing under `retry=None`, which sends a keyed call once too, nor when the server marked the status
`x-should-retry: false`, which no key would have had re-sent, nor for a request that was re-sent (a POST the policy
keyed, the GET a 303 made). A network failure while reading the body is judged as one in the send would be: retryable
for an idempotent or keyed request, not for a POST that was written in full. The flag ignores what stopped the sequence
(spent attempts, the budget, the deadline), since it answers whether sending again later could help.

The refusals headgate makes itself, before the request leaves, are retryable after their `retry_after` while no send of
the call may have been processed: a `CircuitOpenError` after the breaker's cooldown, a `RateLimitError` from a [rate
budget](rate-budgets.md) paused past the deadline, and a `ClientTimeoutError` whose budget turn came after it. One that
refuses a redirect's hop names the attempt it did not send (`..., before attempt 2 was sent`) rather than saying the
call was never sent; after a server took the call's own request (a 303 answering a POST), it is retryable only for an
idempotent method or a key you gave it, and after a 307 or 308 as on the call's first send. A [deadline](deadlines.md)
is a timeout, judged the same way wherever it cut (a first attempt, a retry, the body read): its `ClientTimeoutError` is
retryable while no send of the call may have been processed (it waited for a `max_in_flight` slot, say, or for its auth
to mint a token, or a 401 or a 307 answered what it sent), or when its method is idempotent or it carries a key you gave
it. Errors that sending again cannot cure are not: `ForbiddenDestinationError`, `ResponseTooLargeError`,
`ResponseParseError`, `ClientConfigurationError` and `PageLimitError`. No retry layer judged a token mint's failure, and
nothing of the call was sent, or, on a re-mint, the server refused it with a 401: a network failure the mint raises
itself (from a vendor SDK it calls) is retryable for any failure but those re-sending cannot cure, and a status the
token endpoint answers is retryable when the default policy would re-send it, whatever the client's own policy: as the
endpoint's `x-should-retry: true` or `false` says, else when it is one of the default policy's `statuses` (408, 425,
429, 500, 502, 503, 504), with a 429's or a 503's `Retry-After` as its `retry_after`; any other (a 401, a 403, a 404, a
501) is not. Before that, the client's own policy re-sent the hop where its rules allow, as for any request, so a POST
token request answered 429 or 503 was re-sent only if it carried an idempotency key (see
[auth](auth.md#cachedtokenauth)). Whether a call that is not retryable may still have been processed is
[`sent`](errors.md#what-every-error-carries). Like any error a call raises, a token mint's is retryable only while
sending the call again is safe as it stands: once a send of a POST may have been processed (a 503 under the policy's
key, say), the failure of its re-mint is not. An auth's own request, a mint's hop included, is never the call's, so
what it sent leaves the call as it was: a GET whose token request lost its connection after writing it is retryable.

## Attempt history

The error a call raises carries `attempts`, `retryable`, `retry_after`, and a note per attempt:

```text
attempt 1/3: 503 Service Unavailable (Retry-After 2.0s) after 0.41s
attempt 2/3: ReadTimeout after 30.0s
attempt 3/3: 502 Bad Gateway after 0.12s
```

Notes name statuses and exception types only, never a URL, a header or a message, so they carry no credential.
`str(error)` stays one line; the notes print under the traceback.

## Testing retries

`headgate.testing.FaultyTransport` plays a schedule of faults and records what each attempt sent. See
[testing](testing.md#fault-injection).
