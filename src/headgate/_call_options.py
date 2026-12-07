# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The per-call option bags: :class:`CallOptions`, :class:`RequestOptions`, and the streams' two.

A stream takes :class:`StreamOptions`, and an event stream :class:`EventOptions`.

Each is a closed ``TypedDict``, so a type checker refuses a keyword it does not name, and an option left out is truly
absent: it inherits the view's, the route's or the policy's. ``None`` is a value only of an option that can be off,
which it turns off; one that cannot refuses it, the type checker and :func:`check_overrides` alike. A bag is built on
a private base that is not closed, since a closed ``TypedDict`` cannot be extended.

At runtime ``**options`` would swallow any keyword, so every entry point checks the keys it got with
:func:`~headgate._core.check_options` before anything is sent, and the options this module names with
:func:`check_overrides`.
"""

import math
from collections.abc import Mapping
from typing import Final, cast

# A closed TypedDict (PEP 728) refuses a keyword it does not name, so a stray or misspelled option is a type error.
from typing_extensions import TypedDict

from headgate._core import (
    HEADERS_WANTED,
    check_header_value,
    check_headers,
    check_kind,
    check_str_mapping,
    refuse_none,
)
from headgate._options import Timeouts
from headgate._request_body import Body
from headgate.retry._policy import RetryPolicy

__all__ = [
    "BODY_HINTS",
    "CALL_KEYS",
    "EVENT_KEYS",
    "REQUEST_KEYS",
    "STREAM_KEYS",
    "CallOptions",
    "EventOptions",
    "RequestOptions",
    "StreamOptions",
    "check_overrides",
]


class _EveryCall(TypedDict, total=False):
    """The options every request takes, a verb's, a stream's or a page's."""

    params: Mapping[str, object] | None
    headers: Mapping[str, str]
    timeout: Timeouts
    deadline: float | None
    retry: RetryPolicy | None
    follow_redirects: bool


class _Buffered(_EveryCall, total=False):
    """The options of a request whose response is read whole: every request's, plus its size cap."""

    max_response_bytes: int


class _Bodies(TypedDict, total=False):
    """What a request that may carry a body takes, a verb's or a stream's: the body, and an idempotency key."""

    body: Body | None
    idempotency_key: str


class CallOptions(_Buffered, total=False, closed=True):
    """The per-call options of ``get()``, ``head()`` and :meth:`~headgate.Client.paginate`: a read's, with no body.

    They are all ``get()`` and ``head()`` take, since a GET or HEAD has no body; a verb with a body takes
    :class:`RequestOptions`, these less ``cache_ttl`` plus ``body`` and ``idempotency_key``. An option left out takes
    the view's, the route's or the policy's; ``None`` turns off ``params``, ``deadline``, ``retry`` and ``cache_ttl``,
    and ``headers``, ``timeout``, ``follow_redirects`` and ``max_response_bytes``, which cannot be off, refuse it with
    ``TypeError``.

    * ``params``: query parameters, merged into the URL's own query: it is kept as written, less each parameter whose
      name these give too, and they are sent after it; ``None`` adds none. ``Mapping[str, object]`` so that a client
      can pass a TypedDict (a TypedDict is assignable to no narrower mapping). A value is a ``str``, number, bool or
      ``None``; an ``Enum``, sent as its value; a ``UUID`` or ``Decimal``, sent as its text; a ``date``, ``datetime``
      or ``time``, in ISO 8601; or a list or tuple of them, which repeats the key once per item. Any other value raises
      ``TypeError`` before anything is sent.
    * ``headers``: added to the view's and the client's; a clash is won by the call.
    * ``timeout``: :class:`~headgate.Timeouts` whose set phases replace the view's or the client's; a phase set to
      ``math.inf`` has no limit.
    * ``deadline``: seconds this call may take in all, or ``None`` for no deadline.
    * ``retry``: a :class:`~headgate.RetryPolicy` that replaces the view's, the route's or the client's for this call,
      or ``None`` to send once and never re-send. A POST or PATCH is re-sent only when that is safe, whatever policy
      applies.
    * ``follow_redirects``: ``False`` makes a redirect raise as its 3xx; ``True`` follows it.
    * ``cache_ttl``: this response's cache lifetime in seconds, over ``HttpCache.ttl``, or ``None`` for no lifetime
      limit, so the entry is served until its storage evicts it. The cache is TTL-only either way: it never reads the
      response's own cache headers, ``Cache-Control: max-age`` and ``no-store`` included. A cache stores only GETs and
      HEADs, so no verb with a body takes it. On a call that is not cached (a client without a cache, a route with
      ``cache=None``, a path the cache's rules leave out, a page of a walk of POSTs) it raises ``ValueError``, since
      it would set the lifetime of nothing.
    * ``max_response_bytes``: the cap on this call's body, counted after decompression, in place of
      ``HttpOptions.max_response_bytes``: higher for one large file, or lower for an endpoint that should stay small. A
      cached client holds the body up to it too. It caps the answers the call reads, a 2xx or a declared status; an
      undeclared error keeps the client's cap, so it raises as its status.

    A GET or a HEAD takes no ``idempotency_key``: it is safe, so sending it again changes nothing, and a key means
    nothing on it. Nor does a walk: one key on every page's body would have the server replay the first page's answer.
    """

    cache_ttl: float | None


class RequestOptions(_Buffered, _Bodies, total=False, closed=True):
    """The per-call options a verb with a body takes beyond its URL and ``expect=``: a read's, plus the body and a key.

    It takes no ``cache_ttl``: a cache stores only GETs and HEADs, so a POST, PUT, PATCH, DELETE or QUERY is never
    cached, and the type checker refuses a lifetime for it.

    * ``body``: a :data:`~headgate.Body`, whose class says how it is sent: an :class:`~headgate.EncodedBody` a
      flavor's ``writer`` wrote (``body=NEW_ORDER(order)``), :class:`~headgate.Json`, :class:`~headgate.Form`,
      :class:`~headgate.Multipart` or :class:`~headgate.Raw`; ``None`` is no body. Every body but ``Raw`` is sent
      with its own ``Content-Type`` over the client's default, unless ``headers=`` (the call's or its view's) sets
      one; a ``Multipart`` body then loses the boundary its type names, so leave its ``Content-Type`` to headgate.
    * ``idempotency_key``: the idempotency key this call carries on every attempt, under the policy's
      ``IdempotencyKeys`` header (``Idempotency-Key`` by default), in place of the fresh one ``IdempotencyKeys`` would
      give a POST or PATCH and of the header a view's or the client's ``headers=`` set. Beside that header in the
      call's own ``headers=``, two spellings of one key, it raises ``ValueError``. It cannot be off: ``None`` raises
      ``TypeError``, and a call left without it takes the policy's.
    """


class StreamOptions(_EveryCall, _Bodies, total=False, closed=True):
    """The per-call options of a :meth:`~headgate.Client.stream` whose method may carry a body: RequestOptions but one.

    That is a POST, PUT, PATCH, DELETE or QUERY stream (:class:`~headgate.RequestOptions`). A stream is never
    buffered, so it takes no ``max_response_bytes``, nor a ``cache_ttl``; the rest are a verb's. A GET or HEAD stream
    takes :class:`EventOptions`, these less the body and the key, and refuses a ``body`` and an ``idempotency_key`` at
    runtime too, as ``get()`` and ``head()`` do.
    """


class EventOptions(_EveryCall, total=False, closed=True):
    """The per-call options of :meth:`~headgate.Client.events` and of a GET or HEAD :meth:`~headgate.Client.stream`.

    They are :class:`StreamOptions` less the body and the key: a GET or a HEAD has no body, and is safe, so it takes no
    idempotency key. An event stream a POST opens is a :meth:`~headgate.Client.stream` with ``method="POST"``, which
    takes :class:`StreamOptions`, read with ``aiter_events()``.
    """


#: What to write for each body keyword a verb or ``stream()`` took before ``body=`` said what a body is.
BODY_HINTS: Final = {
    "json": "write body=Json(value)",
    "data": "write body=Form(fields), or body=Multipart(files, fields) with files",
    "content": "write body=Raw(content)",
    "files": "write body=Multipart(files, fields)",
}

#: The keywords each bag names, read once, for :func:`~headgate._core.check_options`.
CALL_KEYS: Final = frozenset(CallOptions.__optional_keys__)
REQUEST_KEYS: Final = frozenset(RequestOptions.__optional_keys__)
STREAM_KEYS: Final = frozenset(StreamOptions.__optional_keys__)
EVENT_KEYS: Final = frozenset(EventOptions.__optional_keys__)


#: What each option that cannot be off takes, and what leaving it out does, for its refusal of ``None``.
_CANNOT_BE_OFF: Final = {
    "headers": (HEADERS_WANTED, "add none"),
    "timeout": ("a Timeouts, such as Timeouts(read=5.0)", "inherit, and set a phase to math.inf for no limit"),
    "follow_redirects": ("a bool", "inherit"),
    "max_response_bytes": ("a number of bytes, an int", "inherit HttpOptions(max_response_bytes=)"),
    "idempotency_key": (
        "a key, a str",
        "inherit: a fresh key from the client's IdempotencyKeys on a POST or PATCH, else none",
    ),
}


def check_overrides(options: Mapping[str, object]) -> None:
    """Check the kind of each option in *options* that is not checked where it is read.

    :raises TypeError: for ``None`` given to an option that cannot be off (``headers``, ``timeout``,
        ``follow_redirects``, ``max_response_bytes`` and ``idempotency_key``), saying what it takes and what leaving it
        out does; for a ``params`` that is not a mapping with ``str`` keys (its values are checked as they are
        encoded), ``headers`` that do not map names to ``str`` values (pairs included), an ``idempotency_key`` that is
        not a ``str``, a ``retry`` that is neither a ``RetryPolicy`` nor ``None`` (``True`` and ``False`` included,
        with what to write instead), a ``follow_redirects`` that is not a ``bool`` and a ``cache_ttl`` that is neither
        a number nor ``None``, and a ``max_response_bytes`` that is not an ``int`` (a ``bool`` included). A
        ``timeout`` of another kind is refused where it is read.
    :raises ValueError: for a ``cache_ttl`` that is not positive and finite, a ``max_response_bytes`` that is not
        positive, and ``headers`` no request can carry: a name that is not an HTTP token, a value holding CR, LF or NUL.
    """
    _refuse_none(options)
    _check_request_kinds(options)
    if "retry" in options:
        retry = options["retry"]
        if isinstance(retry, bool):
            msg = (
                "retry= takes a RetryPolicy, or None to send once (got bool): write retry=None for retry=False, and "
                "make the call on the client rather than its view for retry=True"
            )
            raise TypeError(msg)
        if retry is not None:
            check_kind("retry", retry, RetryPolicy, "a RetryPolicy, or None to send once")
    if "follow_redirects" in options:
        check_kind("follow_redirects", options["follow_redirects"], bool, "a bool; leave it out to inherit")
    ttl = options.get("cache_ttl")
    if isinstance(ttl, bool) or (ttl is not None and not isinstance(ttl, int | float)):
        # No kind at all, so check_kind refuses a bool too, in its own words.
        check_kind("cache_ttl", ttl, (), "seconds, or None for no lifetime limit")
    if isinstance(ttl, int | float) and not (ttl > 0 and math.isfinite(ttl)):
        msg = f"cache_ttl must be a positive finite number of seconds, or None (got {ttl})"
        raise ValueError(msg)
    if "max_response_bytes" in options:
        cap = options["max_response_bytes"]
        if isinstance(cap, bool) or not isinstance(cap, int):
            # No kind at all, so check_kind refuses a bool too, in its own words.
            check_kind("max_response_bytes", cap, (), "a number of bytes, an int")
        elif cap <= 0:
            msg = f"max_response_bytes must be > 0 (got {cap})"
            raise ValueError(msg)


def _refuse_none(options: Mapping[str, object]) -> None:
    """Refuse ``None`` for each option in *options* that cannot be off, saying what it takes and to leave it out."""
    for name, (wanted, left_out) in _CANNOT_BE_OFF.items():
        if name in options:
            refuse_none(name, options[name], wanted, left_out)


def _check_request_kinds(options: Mapping[str, object]) -> None:
    """Check what *options* add to the request: its ``params``, ``headers`` and ``idempotency_key`` (see above)."""
    if (params := options.get("params")) is not None:
        check_str_mapping("params", params, "a mapping of names to values, such as {'q': 'gdp'}", any_values=True)
    if "headers" in options:
        check_headers("headers", options["headers"])
    if "idempotency_key" in options:
        key = options["idempotency_key"]
        check_kind("idempotency_key", key, str, "a key, a str")
        check_header_value("idempotency_key", cast("str", key), "the idempotency key")
