# Deadlines and timeouts

A timeout bounds one phase of one send. A caller cares about something else: how long the **call** may take, retries,
backoff, rate-budget waits, a token mint and the body read included. headgate gives every call a deadline, and fits
each send's timeouts inside it.

## The deadline

`CallPolicy(deadline=60.0)` is the default: every call ends within 60 seconds, or raises `ClientTimeoutError`
(`GET series/GDP: deadline exceeded after 60s`). It is set, from the most specific to the least:

1. the call's `deadline=` (seconds, or `None` for no deadline);
2. a `with_options(deadline=...)` view's;
3. the first matching `Route(fragment, deadline=...)` in `CallPolicy(routes=...)`;
4. the policy's `deadline`.

<!-- docs-test: run -->
```python
from headgate import CallPolicy, Route

policy = CallPolicy(deadline=20.0, routes=(Route("/reports", deadline=300.0),))
```

<!-- docs-test: check -->
```python
report = await client.get(t"reports/{report_id}", expect=REPORT, deadline=600.0)
```

The deadline is measured on the client's clock from the moment the call is prepared, and everything inside it counts:
waiting for the rate budget, every attempt and backoff, an auth flow's own requests (a token mint's hops included),
redirects, and reading the body. Layers
below act on it as well as the outer timer:

- each attempt's connect, read, write and pool timeouts are cut to the time left, so a send cannot outlast the call;
- the retry layer starts no retry, hedge or wait with less than `RetryPolicy.min_attempt_time` (0.05 s) left, and
  raises the last failure with the note `deadline exhausted` instead (`min_attempt_time` never holds back a request's
  first attempt);
- a rate-budget pause that would outlast the deadline is not waited for. On the first attempt the call raises
  `RateLimitError` at once, with `retryable=True` and `retry_after` the pause; on a retry, the call ends with the
  failure it already has, noted `deadline exhausted`;
- a turn in the rate budget that comes at or after the deadline is not waited for. On the first attempt the call
  raises `ClientTimeoutError` at once, naming it as never sent, with `attempts=0`, `retryable=True` and `retry_after`
  the wait it was refused. On a retry, the call ends with the failure it already has, noted `deadline exhausted`, and a
  hedge is simply not sent;
- a redirect's first send that either refusal stops comes after the call's own request was sent, so a
  `ClientTimeoutError` names the attempt it did not send (`POST orders: the rate budget's turn in 60s comes after the
  call's deadline, before attempt 2 was sent`) rather than saying the call was never sent. When a server took that
  request (a 303 answering a POST), either error is `retryable` only for an idempotent method or an idempotency key you
  gave it; after a 307 or 308, which asks for the same request elsewhere, as on the call's first send;
- after a rate-budget wait the send's timeouts are cut again, to what the wait left.

A deadline that passes before the request is sent (waiting for an in-flight slot, say) says so too:
`GET item/3: deadline exceeded after 3s, before attempt 1 was sent`, with `attempts` counting only the sends made.

A deadline is a timeout, which sending again later may beat, so its `ClientTimeoutError` is `retryable` when sending
the call again is safe as it stands: while no send of the call may have been processed, whatever its method (nothing
of it reached the server, as when it waited for a `max_in_flight` slot or for its auth to mint a token, or what did was
answered 401, 307 or 308, which no server sends once it took the request), and otherwise when its method is
idempotent or it carries an idempotency key you gave it. That holds wherever the deadline cut: a GET cut off on its
first attempt, after a 503, or in its body read is retryable, while a POST whose retry wrote its body is not, though
its first send never connected.

A deadline that cuts off an attempt already on the network is a timeout of the origin's, and the
[circuit breaker](breaker.md#what-counts) counts it as a failure; one that passes before the send counts nothing.

For [`stream()`](streaming.md) the deadline bounds opening the stream (every attempt, backoff and the head checks), not
reading it: the caller's pace of iteration decides how long the body takes. **Once the response head has arrived, only
the per-read timeout bounds a stream**: each read waits at most `Timeouts.read`, and a stream that keeps sending runs
past its deadline for as long as it does. So a stream's own `timeout=Timeouts(read=...)` may be longer than its
deadline. To bound the whole stream, wrap the block in `asyncio.timeout`:

<!-- docs-test: check -->
```python
import asyncio

async with asyncio.timeout(600), client.stream("export.csv") as stream:
    async for chunk in stream.aiter_bytes():
        sink.write(chunk)
```

## Timeouts

`Timeouts(connect=10.0, read=30.0, write=10.0, pool=15.0)` are the defaults, per phase, in seconds: obtaining a pooled
connection (`pool`), connecting, writing the request, and waiting for each read. A `Timeouts` sets only the phases it
names, so `CallPolicy(timeout=Timeouts(read=60.0))` keeps the other three defaults. `CallPolicy()` holds `Timeouts()`,
which names none, so its `repr` shows every phase `None`: each takes its default. A phase set to `math.inf`
has no limit of its own (`Timeouts(read=math.inf)`), while one left `None` takes the layer beneath's: under a
deadline, an unlimited phase gets the time the deadline leaves, and it is never refused as longer than the deadline.
The defaults are
`Timeouts.DEFAULT`, and `timeout.over(Timeouts.DEFAULT)` is what a `Timeouts` resolves to on a client, every phase
set. A client computing a deadline from its timeouts reads them there, such as one that leaves every attempt its
whole connect and read timeout:

<!-- docs-test: run -->
```python
from headgate import RetryPolicy, Timeouts

SLOW_READ = Timeouts(read=120.0)
RETRY = RetryPolicy()

phases = SLOW_READ.over(Timeouts.DEFAULT)
assert phases.connect is not None and phases.read is not None  # Timeouts.DEFAULT sets every phase
SLOW_READ_DEADLINE = RETRY.attempts * (phases.connect + phases.read) + (RETRY.attempts - 1) * RETRY.backoff.max_wait
```

The layers stack the same way: a view made with `with_options(timeout=...)` replaces the phases it sets over the
client's, and a call's `timeout=` the phases it sets over the view's. Every value must be positive.

A timeout must fit the deadline it runs under, or it could never take effect: each attempt's timeouts are cut to the
time left. So a timeout longer than that deadline is refused with `ValueError` where it is set: on the client (against
the policy's deadline), on a view, or on a call. Only the phases a `Timeouts` sets are checked. Shortening the deadline
instead is always allowed; cutting the timeouts is what a short deadline is for. To give a slow endpoint a long read
timeout, raise the deadline with it:

<!-- docs-test: run -->
```python
from headgate import Timeouts

reports = client.with_options(timeout=Timeouts(read=300.0), deadline=600.0)
```

## Choosing values

- Keep `read` well below the deadline, or a single slow response takes the whole call and leaves no time to retry it.
- A long export or report endpoint wants a `Route` with a longer deadline rather than a client-wide one.
- `deadline=None` exists for calls that legitimately run unbounded (a long poll); prefer a generous number.
