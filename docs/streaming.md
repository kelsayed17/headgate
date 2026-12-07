# Streaming and uploads

Every verb buffers its response, behind the response size cap, before a reader sees it. `stream()` is for a body that
should not be held whole: a large download, or a server-sent event stream that never ends.

## Streams

<!-- docs-test: check -->
```python
async with client.stream("exports/2026.csv") as stream:
    async for chunk in stream.aiter_bytes():
        sink.write(chunk)
```

`client.stream(url, *, method="GET", **options)` sends the request when the block is entered and
hands it a `Stream` once a 2xx head has arrived. Its options are `headgate.streaming.StreamOptions`: a verb's
[per-call options](configuration.md#per-call-options), `retry=` and `follow_redirects=` included, but `cache_ttl=` and
`max_response_bytes=`, since its body is never buffered. A GET or HEAD stream takes no `body=`, not even `None`, as
`get()` takes none, nor an `idempotency_key=`, which a safe request has no use for, so its options are
`headgate.streaming.EventOptions`, `StreamOptions` less the body and the key, and the type checker refuses both there
too; `method="QUERY"` is the read with a body, and a body keyword (`json=`) on a GET stream is told to write it there.
The stream is opened with `async with`:
`async for` over `client.stream(...)`, or `await` of it, raises `TypeError` saying so. It runs through the same stack
and failure ladder as a verb, except that:

- **a 2xx is the only success.** There is no `expect=`; any other status raises before the block is entered, with a
  bounded head of its body in the error. A 3xx raises unless redirects are followed.
- **the body is never buffered and never capped**, and the response is closed when the block exits, read to the end or
  not.
- **the deadline bounds opening the stream** (every attempt, backoff and the head checks), not reading it. Once the
  response head has arrived, only the per-read timeout bounds the stream, so a stream's own read timeout may be longer
  than its deadline. Wrap the block in `asyncio.timeout` to bound the whole stream.
- **a retry covers opening only.** A failure while the body arrives raises `TransportError` or `ClientTimeoutError`
  from the iteration, after the chunks before it were delivered. Resuming is the caller's decision.
- **the origin's breaker is told of the answer at the response head**, before the block is entered, so a stream that
  is the half-open breaker's probe closes it then, not when the block exits. A 4xx counts as the origin answering, as
  it does for a verb. A network failure mid-body then counts against the origin as one more failure, even when the
  block catches it.
- **an exception the block raises that is not a `ClientError` is the caller's own**, even an `OSError` or an httpx2
  error: it propagates unchanged, the breaker is charged nothing for it, and `CallFinished` reports the status the
  stream opened with and no error.
- the client's `response_check` runs on the response head, before the block is entered.

A `Stream` has `status_code`, `headers` and `request_id`, and three ways to read the body, one per stream:
`aiter_bytes(*, chunk_size=None)` (decoded bytes as they arrive), `aiter_lines(*, max_line_size=1_048_576)` (decoded
text lines) and `aiter_events()`. Each size is an `int` of at least 1, or `None` where it may be: one below 1 raises
`ValueError` where the iterator is asked for.

`aiter_lines` splits where `str.splitlines` does, as httpx2's does, and raises `ResponseTooLargeError` for a line past
`max_line_size` characters (`None` for no limit), before it ends if it never does. It counts characters of the decoded
text, where `aiter_events` counts an event's `max_event_size` in bytes as they arrived, so the one default bounds the
two differently: a line of 600,000 `é` is 600,000 characters, within the limit, and as an event's data 1.2 MB, past it.
It decodes by the response's `charset`: one that is no text encoding (`base64`, `rot13`) is read as UTF-8, as no
`charset` is, and a body the `charset` cannot decode raises `ResponseParseError`.

## Server-sent events

<!-- docs-test: check -->
```python
import asyncio
import contextlib

from headgate import TransportError


async def follow_feed() -> None:
    resume_from, wait = None, 3.0
    while True:
        async with client.events("feed", last_event_id=resume_from) as stream:
            with contextlib.suppress(TransportError):  # the connection dropped: resume after the last event read
                async for event in stream.aiter_events():
                    handle(event.event, event.data)
            resume_from = stream.last_event_id
            if stream.reconnect_after is not None:
                wait = stream.reconnect_after
        if stream.status_code == 204:
            return  # the server said stop
        await asyncio.sleep(wait)
```

`client.events(url, ...)` is `stream()` of a GET with two defaults: it sends `Accept: text/event-stream` unless your
`headers=` name an `Accept`, and each read has no time limit (`math.inf`) unless your `timeout=` sets `read`, since an
event stream may be quiet for minutes. The deadline bounds opening it, as for any stream, and `asyncio.timeout` around
the block bounds the whole of it. It takes every option `stream()` does but the body and the idempotency key (its
options are `headgate.streaming.EventOptions`), and `last_event_id=`, which `stream()` does not: a raw stream that
needs the header sends it in `headers=`. A body keyword raises `TypeError`, since a GET has none: an event stream a POST
opens is `stream(url, method="POST", body=..., headers={"Accept": "text/event-stream"})`, read with `aiter_events()`.
So does `idempotency_key=`, as on `get()`: a GET is safe, so a key means nothing on it.

`aiter_events(max_event_size=1_048_576)` parses each event as soon as its blank line arrives, by the WHATWG grammar,
into an `httpx2.ServerSentEvent`: `event`, `data` (multi-line joined), `id` and the `retry` its block named. The body is
UTF-8 whatever its `charset` says, a leading byte order mark is skipped, and a block without data (an `event: ping`
heartbeat, a `retry:` or `id:` alone) is not an event, so `event.data` is always what a `data:` field sent, as text:
a flavor's `decode(event.data, Quote)` reads it into a type. A response
that does not declare `text/event-stream` raises `ResponseParseError` at once, but a 204, which has no events whatever
its `Content-Type`; an event larger than `max_event_size` bytes (`None` for no limit) raises `ResponseTooLargeError`,
however the body is cut into chunks. A comment is never part of an event, and is dropped as it arrives. The 1 MiB
default is `headgate.streaming.DEFAULT_MAX_EVENT_SIZE`.

The loop above follows a feed as a browser's `EventSource` does: it re-opens the stream whenever it ends, dropped or
not, after the last event it read, and stops when the server answers 204. A failure to open it, which the client
retries as it retries any call, raises from the `async with` and ends the loop.

`stream.last_event_id` is the id to resume after: the one the server last set, or until it sets one, the
`last_event_id=` the stream was opened with, as an `EventSource` keeps it across a reconnect, so a stream that drops
before it sends an id still resumes where the one before it left off. It is `None` when neither set one (a `stream()`
is opened with none) and `""` once the server resets it with an empty `id`. Pass it as `events(last_event_id=)` when
re-opening, and the request carries `Last-Event-ID` (none when it is empty) so the server resumes after it, UTF-8
encoded, as the HTML standard sends it, since an id is any text. Read it after the iteration, where a drop does not
skip it: a drop raises `TransportError` out of the `async for`, and the loop reads the id after the `suppress` that
catches it.

`stream.reconnect_after` is the reconnection time this stream's last `retry:` set, in seconds like every other duration
(the wire's `retry:` is in milliseconds), and `None` until one does. A `retry:` alone, in a block without data, sets it
too, and it holds through the stream's later events until another replaces it, while an event's own `retry` is only
the field its block named, in milliseconds. A `retry:` past 2**63 - 1 is held at that. A stream starts at `None`
whatever an earlier one set, where an `EventSource` keeps one reconnection time across its reconnects, so the loop
keeps the last one it read in `wait`, which starts at 3 seconds, and waits that long before re-opening.

A 204 is the server saying stop, as the HTML standard has it: `events()` opens it as a stream without events, so the
block ends cleanly, and the loop returns on its `status_code`.

For an event stream that is short and bounded, the buffered `as_events` reader returns every event in a body, parsed
the same way (see [responses](responses.md#readers)).

## Request bodies

A verb takes **`body=`**, a value a flavor's `writer` wrote: the mirror of `expect=`, built once at import, so
a writer takes only its own type.

<!-- docs-test: check -->
```python
from headgate.msgspec import writer

NEW_ORDER = writer(NewOrder)

placed = await client.post("orders", body=NEW_ORDER(order), expect=ORDER)
```

It is sent with the writer's `Content-Type` (`application/json` for these codecs) unless the call's `headers=`, or
its view's, sets another; a `Content-Type` among the client's default headers does not count. It is bytes, so the call
stays retryable. `body=` takes one `Body`, whose class says what it is:

| `body=` | Sent as | Sent again on a retry or a 307/308 |
| --- | --- | --- |
| `EncodedBody`, from a `writer` | its bytes, with its `Content-Type` | yes |
| `Json(value)` | JSON of builtins (a codec's `to_builtins` builds them), `application/json` | yes |
| `Form(fields)` | `application/x-www-form-urlencoded`, and with no fields an empty body of that type | yes |
| `Multipart(files, fields)` | `multipart/form-data`: files as httpx2 takes them, beside form fields | unless a file cannot be rewound |
| `Raw(content)` | bytes, an async iterable of bytes, or a callable returning one | unless it is an async iterable |

A `Json` is encoded once, where it is built, so a value JSON cannot carry raises there: a `TypeError` for one that is
not builtins, naming its type, and a `ValueError` for `NaN` or an infinity. Its read-only `value` is what it was built
from, and a change to that value afterwards is not sent; `copy.replace(body, value=...)` builds another.

`Raw` takes a `RawContent`:

- `bytes`, sent as they are, and retryable;
- an async iterable of `bytes`, streamed once. The body is then **never sent again**: the request carrying it is not
  re-sent, and a redirect that asks for the body again (a 307 or 308, or a 301 answering anything but a POST) is not
  followed but raised as its 3xx, both with a note saying why. The GET a 303 makes of the call carries no body, so it
  is re-sent, and its redirects followed, as any GET's are;
- a callable returning such an iterable: a **factory**, called once for each send, so the call stays retryable and
  redirects are followed. Prefer this for a file.

A `Multipart`'s files are an `UploadFiles`, as httpx2 takes them: `{"name": file}`, each an `UploadFile`, the file
alone or in a `(filename, file)`, `(filename, file, content_type)` or `(filename, file, content_type, headers)` tuple,
where the file is bytes, text or a binary file object. Anything else raises `TypeError` naming its field, where the
`Multipart` is built. The file alone is an `UploadContent`: type a parameter that takes one with it, so that it fits
in an entry's tuple, where an `UploadFile` does not. A file object is anything with a `read`, as httpx2 reads one.
One that is neither a regular file nor in memory, such as a pipe, or one with only its `read`, cannot be rewound, so
the call is sent once. `Raw(...).replayable` and `Multipart(...).replayable` say which a body is.

<!-- docs-test: check -->
```python
from collections.abc import AsyncIterator
from pathlib import Path

import anyio

from headgate import Multipart, Raw, nothing


async def chunks(path: Path) -> AsyncIterator[bytes]:
    async with await anyio.open_file(path, "rb") as f:
        while chunk := await f.read(64 * 1024):
            yield chunk


await client.put(t"blobs/{blob_id}", expect=nothing, body=Raw(lambda: chunks(path)))
await client.post(
    "reports", expect=nothing, body=Multipart({"report": ("q3.csv", csv_bytes, "text/csv")}, {"kind": "q"})
)
```

A call has one body, so no two can conflict. `Raw` content that is none of the three (a `str`, which you encode first, a
`bytearray`, a list) raises `TypeError` naming it, and so does a `body=` that is no `Body` (bare `bytes` or a `dict`).
A `SigningAuth` reads a streamed body before the first send, so its signature can cover it and a 401 can send it
again. A `CachedTokenAuth` does not: after a 401 that re-mints, it sends again a body that can be sent twice (bytes, or
a function that starts the stream afresh, `Raw(lambda: chunks(path))`), but not a one-shot stream (`Raw(chunks(path))`),
whose 401 reaches the caller as `AuthError`; the rejected token is dropped, so the next call mints.
