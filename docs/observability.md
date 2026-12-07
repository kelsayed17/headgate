# Observability

headgate writes no log records. A client reports what it does as **typed events** to the observers you install, its
errors carry what a diagnosis needs (see [errors](errors.md)), and the state of its breakers and a count of failing
observers are readable on demand. What to record, where, and at what level is the application's decision.

## Events

An observer is any object with a `notify(event)` method, passed to the client as `observers=(...)`:

<!-- docs-test: run -->
```python
from headgate import Client
from headgate.events import CallFinished, Event, RateLimited


class Metrics:
    def notify(self, event: Event) -> None:
        match event:
            case CallFinished(call=call, status_code=status, error=error, elapsed=elapsed):
                record_call(call.method, call.template or call.url, status, error, elapsed)
            case RateLimited(delay=delay, reason=reason):
                record_wait(reason, delay)
            case _:
                pass


client = Client(base_url="https://api.example", observers=(Metrics(),))
```

`notify` is a plain method, called in line and never awaited, so `Client()` refuses an observer whose `notify` is
async: a coroutine function, a `functools.partial` of one, or an object whose `__call__` is one. Its events would be
dropped. A plain `notify` that returns a coroutine all the same (`lambda event: queue.put(event)` on an
`asyncio.Queue`) is told only once it is called: each event it returns one for counts as a failure in
`observer_failures()`, and the coroutine is closed unrun, as nothing would await it. Hand slow work (a network sink)
to a queue, with `put_nowait`, or a task.

| Event | When | Carries |
| --- | --- | --- |
| `CallStarted` | a call's request is built | `call` |
| `AttemptFinished` | each send ends: a response head arrived, or it raised | `attempt`, `status_code` or `error`, `elapsed` |
| `RetryScheduled` | the retry layer will send again | `attempt`, `delay`, `reason` (`"503"`, `"ConnectError"`, `"hedge"`) |
| `RateLimited` | the rate budget held the call, or its response paused the budget | `delay`, `reason`: `paced`, `throttled`, `paused`, `pushback` |
| `BreakerChanged` | an origin's breaker changed state | `origin`, `previous`, `state`, `failures`, `call` |
| `CacheChecked` | the cache checked the call, or could not store its answer | `outcome`, a `CacheOutcome`: `hit`, `miss`, `coalesced`, `degraded`, `unstored` |
| `DeprecationNoticed` | the response announced deprecation or a sunset | `deprecated`, `deprecated_at`, `sunset_at`, `link`, `sunset_link` |
| `CallFinished` | a call ends, either way | `status_code`, `error` (the exception type's name; not that of a non-`ClientError` a `stream()` block raised itself), `attempts`, `elapsed` |

Every call event is a `CallEvent` and carries `call`, a `CallInfo`: the `method`, the `url` as given (sanitized), the
`template` (the t-string template, `"series/{series_id}"`, OpenTelemetry's `url.template`, or `None` for a literal
string or an `httpx2.URL`), the absolute `full_url` (sanitized, and filled with or without observers), and a process-unique `call_id` that groups the events of one call among many concurrent
ones. Durations are seconds on the client's clock.

Events carry **sanitized data only**: no header, no body, no credential. They are frozen dataclasses, so an observer can
queue them for another thread.

Observers run inline, in the order given, on the task making the call; hand slow work to a queue. An exception an
observer raises never reaches the call: it is swallowed and counted per observer class in
`headgate.health.observer_failures()`, as a coroutine its `notify` returns is. A client without observers builds no
events at all.

## OpenTelemetry

`pip install 'headgate[otel]'` (it needs only `opentelemetry-api`; bring your own SDK):

<!-- docs-test: run -->
```python
from headgate import Client
from headgate.otel import OpenTelemetryObserver

otel = OpenTelemetryObserver()  # the global tracer and meter providers by default
client = Client(base_url="https://api.example", observers=(otel,), middleware=(otel,))
```

It is both an observer, which turns a call's events into its span, and a middleware, which writes the span's trace
context onto every attempt, so the same instance is passed as both. Either alone half-works, so `Client()` raises
`ValueError` for one given in `observers=` or `middleware=` alone, naming the other. Put it first among the middleware,
so every other middleware runs inside its span. Every call then gets:

- **one CLIENT span per logical call**, named `GET` or `GET series/{series_id}`, covering every attempt, backoff wait,
  token mint and the body read, with the stable HTTP semantic-convention attributes: `http.request.method`,
  `server.address`, `server.port`, `url.full` (redacted), `url.template`, `http.response.status_code`,
  `http.request.resend_count` and `error.type` (the status for a 4xx or 5xx, else the `ClientError` class name). A
  failed call's status is `ERROR`; a cancelled call's is left unset;
- **the `http.client.request.duration` histogram**, with the same attributes less `url.full`, `url.template` and
  `http.request.resend_count`;
- **W3C Trace Context on every attempt**: `traceparent` (and `tracestate`) is written onto each send, re-sends included,
  and the call's span is current while an attempt is in flight. Baggage is not sent unless you pass a propagator that
  sends it, and no context at all with `propagator=CompositePropagator([])` (`opentelemetry.propagators.composite`),
  for spans that stay your own. With `tracer_provider=NoOpTracerProvider()` (`opentelemetry.trace`) it records no
  span and sends the caller's own context on.

It works with any SDK `TracerProvider`, with Logfire, and with Sentry's OpenTelemetry integration. For a span per
physical send as well, add `opentelemetry-instrumentation-httpx`'s `HTTPX2ClientInstrumentor().instrument()`: it
patches httpx2's network transport, below headgate's stack, so its spans nest under headgate's. Both then record
`http.client.request.duration`, so give one a no-op meter provider (`OpenTelemetryObserver(meter_provider=...)`).

## Request ids

Every `ClientError` and every `Stream` has `request_id`, read from the first of `HttpOptions.request_id_headers` the
response carries: `x-request-id`, `request-id`, `x-amzn-requestid`, `x-ms-request-id` and `cf-ray` by default. Put a
provider's own header first if it uses another.

## Deprecation and sunset

A provider retiring an endpoint says so on its responses. When a response carries a valid `Deprecation` header (RFC
9745's `@<epoch>` date, or the older `true` or HTTP-date forms) or a `Sunset` date (RFC 8594), the call emits a
`DeprecationNoticed` event with the parsed dates and the `rel="deprecation"` and `rel="sunset"` links, resolved and redacted.
Its `deprecated` is whether the endpoint is deprecated now: `True` for `Deprecation: true` and for a date the client's
wall clock has reached, and `False` for a date to come, which RFC 9745 reads as when the endpoint will be deprecated,
and for a `Sunset` alone; `deprecated_at` holds the date either way.
An observer that alerts on it finds every endpoint a client depends on that is going away, before it does.

## User-Agent

Every request carries `User-Agent: headgate/<version> httpx2/<version> python/<version>`, each
[request of its own](auth.md#requests-of-the-flows-own) an auth flow sends included, a `CachedTokenAuth` mint's hops
among them, unless it sets its own. Such a request's URL is logged with every query value redacted, since its
parameters need no declaration.
`HttpOptions(user_agent="shop-sync/1.4")` puts your product token first, which is what a provider's support team sees.
A `User-Agent` in `HttpOptions(headers=...)` replaces it entirely, so the two together raise `ValueError`: give one.

## Health snapshots

`headgate.health` reads the state that says something is degraded, as fresh copies a metrics callback can poll:

- `breaker_snapshots(registry)`: a `BreakerSnapshot` per origin, of the registry you pass, with its `state`, whether
  it is `refusing` calls now, and its consecutive `failures` since the last success. A client's breakers are its own
  unless it is given a registry, so to watch them, build one and give it to the clients:
  `breaker=BreakerRegistry(BreakerPolicy())`;
- `observer_failures()`: per observer class, keyed by its module and qualified name (`"myapp.metrics.Exporter"`),
  how many events its `notify` raised on or returned a coroutine for (closed unrun), across the process, since an
  observer that fails cannot be told of it through observers.

A broken cache is not counted here: each call that found it broken reports a `CacheChecked` event with outcome
`degraded`, or `unstored` when its answer could not be stored, which an observer counts with the call it names.
