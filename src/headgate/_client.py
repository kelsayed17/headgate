# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The client: :class:`Client`, a policy layer over ``httpx2.AsyncClient`` that an SDK holds.

httpx2 does the URL joining, headers, timeouts and connection pooling. This adds retries, rate limiting, a per-origin
circuit breaker, a deadline, a response-size cap, events, and the mapping of every failure onto the ``ClientError``
tree. It orchestrates; each policy lives in its own module, and the transport stack under ``httpx2.AsyncClient`` is
assembled in :mod:`headgate._stack`.

Every call (a verb, :meth:`~Client.stream`, each page of :meth:`~Client.paginate`) is packed into a
:class:`_Call` and runs through the same steps:

1. :meth:`~Client._prepare` renders the URL, builds the ``httpx2.Request`` once, and stamps the call's
   :class:`~headgate._core.CallContext` on it: method, sanitized URL, template, deadline, retry override, body
   replayability, idempotency key and redirect choice;
2. :meth:`~Client._reported` emits ``CallStarted`` and ``CallFinished`` around the call and adds its notes to
   the error it raises; :meth:`~Client._deadline` bounds it by its deadline;
3. :meth:`~Client._exchange` sends the request under the origin's circuit breaker, through the transport
   stack, and :meth:`~Client._sent` maps a network failure or a surviving 429/5xx onto a ``ClientError``
   (:mod:`headgate._failures`), charging the breaker with what the exchange showed;
4. a verb caps the body (:func:`headgate._body.read_capped`) and reads it through the call's declared responses
   (:meth:`~Client._dispatch`); ``stream()`` hands the open response to the caller's block instead.

The six verbs are written out rather than generated so that each keeps an exact signature for type checkers and IDEs;
every body is a single call into :meth:`Client._request`.
"""

import asyncio
import contextlib
import copy
import functools
import math
import re
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from string.templatelib import Template
from types import TracebackType
from typing import Final, Literal, Self, Unpack, cast, final, get_args, overload

import httpx2

from headgate._auth import (
    MINTING,
    Auth,
    CallAnswerError,
    check_timing,
    hold_timing,
    hop_request,
    mint_hop_failure,
    raised_by_the_flow,
    refuse_auth_headers,
    refuse_jar_cookie,
    was_checked,
)
from headgate._body import read_capped, read_head
from headgate._call_options import (
    BODY_HINTS,
    CALL_KEYS,
    EVENT_KEYS,
    REQUEST_KEYS,
    STREAM_KEYS,
    CallOptions,
    EventOptions,
    RequestOptions,
    StreamOptions,
    check_overrides,
)
from headgate._core import (
    BREAKER_GATE,
    EXPLICIT_HEADERS,
    SILENT,
    BudgetBacklogError,
    CallContext,
    Emitter,
    ExplicitHeaders,
    Observer,
    Slot,
    Timing,
    check_header_line,
    check_header_value,
    check_kind,
    check_options,
    keep_deadline,
    named,
    policy_is_disabled,
    url_path,
)
from headgate._deprecation import announce_deprecation
from headgate._errors import ClientError, ClientTimeoutError, RateLimitError
from headgate._failures import (
    SHAPE_ERRORS,
    CallSite,
    is_reader_misuse,
    is_transient_status,
    loggable_url,
    parse_error,
    refusal_error,
    shorten,
    status_error,
    transient_status_error,
    transport_error,
)
from headgate._middleware import Middleware
from headgate._options import (
    KEYED_METHODS,
    CallPolicy,
    HttpOptions,
    Route,
    RouteOptions,
    Timeouts,
    check_base_url,
    check_deadline,
    check_hooks,
    check_middleware,
    check_observers,
    check_timeout_fits,
    httpx_timeout,
    match_route,
    reject_upstream_httpx,
)
from headgate._redirects import redirect_method
from headgate._request_body import (
    Body,
    EncodedBody,
    Lowered,
    Writer,
    encoded_json,
    lowered,
    wire_pairs,
)
from headgate._responses import Expect, Reader, ResponseCheck, accepts, reader_hint, with_answers
from headgate._stack import (
    NETWORK_OVERRIDE,
    OFFLINE_TRANSPORTS,
    Credentials,
    UnmatchedRequestError,
    build_http_client,
    build_transport_stack,
    check_halves,
)
from headgate._url import CallUrl, render_path, route_template, sanitize_url, with_query_pairs, without_query_names
from headgate._view import KEEP, ROOT_DEFAULTS, VIEW_KEYS, ViewOptions
from headgate.breaker import BreakerRegistry
from headgate.breaker._breaker import BreakerOpenError, CircuitBreaker, Transition, Verdict
from headgate.breaker._registry import NO_BREAKER, Breaker, table_of
from headgate.cache._policy import HttpCache, caches_request
from headgate.cache._transport import (
    HAS_BODY,
    MAX_RESPONSE_BYTES,
    STREAMED,
    UNCACHED,
    host_untested,
    served_from_cache,
    stamp_ttl,
    store_accepted,
)
from headgate.errors import CircuitOpenError, DecodeError, ForbiddenDestinationError, RefusedError
from headgate.events import BreakerChanged, CallFinished, CallInfo, CallStarted
from headgate.pagination import Pager, PageRequest, WritingPager
from headgate.pagination._paginated import PageWalk, Paginated, check_page_budget, first_request
from headgate.ratelimit._budget import BudgetPausedError, RateBudget, pacer_of
from headgate.ratelimit._budgets import CALL_BUDGET, Lane, PathBudgets
from headgate.ratelimit._rate import Rate
from headgate.retry._policy import (
    FRESH_KEY,
    NETWORK_ERRORS,
    PROCESSED,
    REPLAYABLE_BODY,
    RETRY_OUTCOME,
    RETRY_POLICY,
    SEND_ONCE,
    RetryBudget,
    RetryPolicy,
    ledger_of,
    repeatable,
)
from headgate.streaming import Stream
from headgate.streaming._stream import Opener, OpenStream
from headgate.timing import Clock, current_timing, timing_override

__all__ = ["Built", "Client", "Method", "built_with", "call_url_text"]

type Method = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "QUERY"]
"""The HTTP methods a client sends: one verb each, and :meth:`Client.stream`'s ``method``."""

#: The methods :data:`Method` names, in its order: what ``stream(method=)`` takes.
_METHODS: Final = get_args(Method.__value__)

#: What makes an object a :class:`~headgate.pagination.Pager`, besides its ``read``.
_PAGER_METHODS: Final = ("first", "page_items", "next_page")

#: How much of a refused or failed streamed response is read, for the ``ClientError``'s body snippet.
_STREAM_ERROR_HEAD_BYTES = 4096

#: The media type ``events()`` asks for.
_EVENT_STREAM: Final = "text/event-stream"

#: Network errors that say nothing of the origin's health, so its breaker is not charged with them: a request httpx2
#: refused to write, a scheme it cannot speak, our own connection pool running out of connections, and a redirect chain
#: past ``max_redirects`` (the origin answered every hop; the loop is one URL's configuration, as a 4xx is).
_LOCAL_FAILURES = (httpx2.LocalProtocolError, httpx2.UnsupportedProtocol, httpx2.PoolTimeout, httpx2.TooManyRedirects)

#: The running timer of the call's deadline, put on its context by ``Client._deadline``: whether it fired is
#: what tells the deadline cutting an attempt off from the caller's task being cancelled.
_DEADLINE_TIMER = Slot[asyncio.Timeout]("deadline_timer")

#: The attribute marking a ``ClientError`` a call has reported, so an enclosing stream leaves it as that call's.
_REPORTED = "headgate.reported"

#: The origin a walk's first page was sent to, set while ``paginate`` fetches a later page, whose URL the server chose:
#: the call's own ``headers=`` reach that origin and trusted ones only (see :class:`~headgate._core.ExplicitHeaders`).
_WALK_ORIGIN = ContextVar[httpx2.Origin | None]("headgate_walk_origin", default=None)

#: Why a GET or a HEAD takes no idempotency key, for its refusal: ``get()``'s and ``head()``'s, and a stream's.
_SAFE_KEY: Final = (
    "a {method} is safe: sending it again changes nothing, so a key means nothing on it; leave idempotency_key= out"
)

#: What ``get()`` and ``head()`` say of a body keyword: neither method takes one, and ``query()`` is the read that does;
#: and of ``idempotency_key=``, which neither takes either.
_NO_BODY_HINTS: Final = {
    method: {
        **dict.fromkeys(
            ("body", *BODY_HINTS),
            f"a {method} has no body, and the cache does not key one: use query(), the safe read with a body",
        ),
        "idempotency_key": _SAFE_KEY.format(method=method),
    }
    for method in ("GET", "HEAD")
}

#: Why a GET or HEAD ``stream()`` takes no body: what its ``body=`` and its body keywords are told.
_NO_STREAM_BODY: Final = (
    "a {method} has no body, and the cache does not key one: use method='QUERY', the safe read with a body"
)

#: What a GET or HEAD ``stream()`` says of a body keyword: the read with a body, and how a body is written; and of
#: ``idempotency_key=``, which neither takes, as ``get()`` and ``head()`` say.
_NO_BODY_STREAM_HINTS: Final = {
    method: {
        **{keyword: f"{_NO_STREAM_BODY.format(method=method)}, and {hint}" for keyword, hint in BODY_HINTS.items()},
        "idempotency_key": _SAFE_KEY.format(method=method),
    }
    for method in ("GET", "HEAD")
}

#: What a GET or HEAD ``stream()`` takes: a stream's options less the key; its ``body=`` is refused on its own.
_SAFE_STREAM_KEYS: Final = STREAM_KEYS - {"idempotency_key"}

#: What ``events()`` says of a body keyword: it opens a GET, and an event stream a POST opens is a ``stream()``; and of
#: ``idempotency_key=``, which a GET takes none of, as ``get()`` says.
_EVENT_HINTS: Final = {
    **dict.fromkeys(
        ("body", *BODY_HINTS),
        "events() opens a GET, which has no body; for an event stream a POST opens, write stream(url, method='POST', "
        "body=...) and read its aiter_events()",
    ),
    "idempotency_key": f"events() opens a GET, and {_SAFE_KEY.format(method='GET')}",
}

#: What a verb with a body says of a body keyword, and of ``cache_ttl=``, which only a read takes.
_BODY_VERB_HINTS: Final = {
    **BODY_HINTS,
    "cache_ttl": "a cache stores only GETs and HEADs, so a verb with a body is never cached: leave cache_ttl= out",
}

#: What ``paginate`` says of a body keyword: a walk's body is the raw value its pager rewrites, ``payload=``; of
#: ``idempotency_key=``, which no page of a walk can carry; and of the keywords it took before: ``limit=``, its page
#: budget, ``expect=``, the reader its pager now carries, and ``pages=``, its pager.
_WALK_BODY = "a walk's body is payload=, the value its pager rewrites for each page"
_WALK_HINTS = {
    **dict.fromkeys(("body", "json", "data", "content", "files", "query"), _WALK_BODY),
    "idempotency_key": (
        "a GET page is safe, so a key means nothing on it, and one key on every POST page's body would have the server "
        "replay the first page's answer; each POST page gets a fresh key of its own from IdempotencyKeys"
    ),
    "limit": (
        "a walk's page budget is max_pages=, and on_limit='stop' ends the walk there without raising; an API's own "
        "limit goes in params="
    ),
    "expect": (
        "a walk's reader is its pager's, which reads every page: pass it first, as in Cursor(reader(Page), items=..., "
        "next=..., param=...)"
    ),
    "pages": "a walk's pager is pager=, as in pager=Cursor(reader(Page), items=..., next=..., param=...)",
}

#: Why a walk's page with a body refuses ``cache_ttl=``.
_UNCACHED_PAGE = (
    "cache_ttl= sets a cached response's lifetime, but a page with a body is a POST, which no cache stores: leave "
    "cache_ttl= out of a walk of POSTs"
)

#: Why a walk of POSTs refuses one fixed idempotency key.
_ONE_KEY_FOR_EVERY_PAGE = "an idempotency key would be sent with every page's body; a walk of POSTs takes none"

#: The option groups a client gets when it passes none: frozen, so one instance serves every client.
_DEFAULT_POLICY = CallPolicy()
_DEFAULT_HTTP = HttpOptions()


@dataclass(frozen=True, slots=True)
class _Call:
    """One call as a verb received it: what to send, and its options."""

    method: Method
    url: CallUrl
    options: CallOptions | RequestOptions | StreamOptions | EventOptions


class _BlockError(Exception):
    """An exception a ``stream()`` block raised, carried past the exchange's failure mapping to be raised unchanged."""

    def __init__(self, error: Exception) -> None:
        """Carry *error*."""
        super().__init__()
        self.error = error


class _Report:
    """The final status of a call, for its ``CallFinished`` event: set as soon as a final response head arrives."""

    __slots__ = ("status_code",)

    def __init__(self) -> None:
        """Start with no status."""
        self.status_code: int | None = None


@dataclass(frozen=True, slots=True)
class _Prepared:
    """A built request, its call's context, whether its redirects are followed, and what its events report."""

    request: httpx2.Request
    context: CallContext
    follow_redirects: bool
    report: _Report = field(default_factory=_Report)


@dataclass(frozen=True, slots=True)
class Built:
    """What a client was built with, for :mod:`headgate.testing` to read back: its cache, budgets, pool and breakers."""

    cache: HttpCache | None
    budgets: PathBudgets
    http: httpx2.AsyncClient
    breakers: BreakerRegistry | None


#: The key a client keeps its :class:`Built` under, in its ``__dict__``, which a view (a shallow copy) shares.
_BUILT = "headgate.built"


def built_with(client: Client) -> Built:
    """Return what *client* (or the client a view was made from) was built with.

    :raises TypeError: for anything but a :class:`Client`, such as the SDK that holds one.
    """
    if not isinstance(client, Client):
        msg = f"{type(client).__name__} is not a Client: pass the Client it holds"
        raise TypeError(msg)
    return cast("Built", vars(client)[_BUILT])


@final
class Client:
    """An HTTP API client, configured through ``__init__``, which builds the transport stack once.

    An SDK holds one rather than inheriting from it (``self._http = Client(...)``), and calls its verbs; subclassing
    it raises ``TypeError``. Every :class:`~headgate.ClientError` it raises names who failed as its ``source``: for a
    failure of the call, its ``base_url``'s host, with a port that is not the scheme's default; for a failure of the
    auth's own work, the auth's class name.

    **Failure policy.** Every verb takes the call's declared responses as ``expect=`` and returns what the matching
    reader read, or raises a :class:`~headgate.ClientError` subtype:

    * ``TransportError`` / ``ClientTimeoutError``: a network failure or timeout, or the call's deadline passing;
    * ``CircuitOpenError``: the origin's breaker refused the call without sending it;
    * ``RateLimitError``: a 429 that survived retries, a rate budget the server paused past the call's deadline, or a
      quota refusal a reader found inside a 2xx;
    * ``UpstreamStatusError``: a 5xx that survived retries, a status the call did not declare, or a refusal carrying
      the status it arrived with (401/403 become ``AuthError``);
    * ``ForbiddenDestinationError``: a hop the SSRF guard refused (``SecurityOptions(block_private_hosts=True)``), an
      auth's own request (a token mint's hop) redirected off its origin, or a body an auth wrote sent off the trusted
      ones;
    * ``ResponseParseError``: a 2xx body the reader could not read;
    * ``ResponseTooLargeError``: a body past the call's ``max_response_bytes``, else ``HttpOptions.max_response_bytes``.

    There is no ``None`` return except from a reader that returns it (:data:`~headgate.nothing`): every undeclared
    non-2xx raises, a 404 included. A non-2xx the provider documents as an answer is declared with
    :meth:`Expect.on <headgate.Expect.on>` and comes back as its own wire type.

    **Per-call options** are :class:`~headgate.RequestOptions`, and for the reads :meth:`get` and :meth:`head`
    :class:`~headgate.CallOptions`. An option left out takes the view's, the route's or the client's. ``None`` turns
    off an option that can be off: ``retry=None`` sends once and never re-sends (a POST or PATCH is already re-sent
    only when that is safe, see :class:`~headgate.RetryPolicy`), ``deadline=None`` sets no deadline, a read's
    ``cache_ttl=None`` no cache lifetime, ``params=None`` and ``body=None`` add none; ``headers=``, ``timeout=``,
    ``follow_redirects=``, ``max_response_bytes=`` and ``idempotency_key=`` cannot be off, and refuse ``None`` with
    ``TypeError`` saying to leave the option out to inherit. ``retry=RetryPolicy(...)`` replaces the policy for the
    call, and ``follow_redirects=False`` makes a redirect raise as its 3xx. A read's ``cache_ttl=`` (a ``CallOptions``
    key, which no verb with a body takes) sets this response's cache lifetime. ``idempotency_key=`` is a
    ``RequestOptions`` key: a GET or a HEAD, which is safe, takes none. A keyword no option names raises ``TypeError``
    before anything is sent. :meth:`with_options` makes a view whose calls take other defaults for headers, timeouts,
    deadline, retry and redirects.

    **URLs.** A call's URL is a path, joined onto ``base_url``, or an absolute http or https URL. A t-string URL
    (``t"series/{series_id}"``) is rendered with every interpolation escaped as one path segment (``/``, ``?``, ``#``
    and whitespace percent-encoded, and a value of only dots too, which httpx2 would resolve), and an empty value, which
    no segment can be, raises ``ValueError``: that is a programming error at the call site. Its template is the call's
    ``CallInfo.template`` in events. An absolute ``httpx2.URL`` is passed through verbatim, so a paginator can forward a
    cursor URL from a response body; a ``str`` is passed through the same way, since only a t-string is escaped. A
    relative ``httpx2.URL`` raises ``TypeError``, since its only use would be to skip escaping, and so does a URL of any
    other kind. A URL with a scheme and no host (``mailto:ops@api.example``, or ``ops:cancel``, whose first segment
    holds a ``:``), or a host and no scheme (``//cdn.example/x``), is neither a path nor an absolute URL, and raises
    ``ValueError`` naming it: httpx2 would join it onto ``base_url`` less its scheme or its host. A path whose first
    segment holds a ``:`` is written after ``./``. A t-string's scheme is its literal text's alone, so a value never
    makes one: ``t"{oid}:cancel"`` is a path, whatever ``oid`` holds. A computed ``str``,
    such as an f-string, does not type-check under a checker that enforces ``LiteralString`` (ty, pyright), because it
    skipped escaping; at runtime it is sent as written. A URL httpx2 cannot parse raises the root ``ClientError``, since
    such a URL often comes from the wire rather than the code; a redirect to one is the host's failure, a
    ``TransportError``. Every message names a URL redacted and cut to a few hundred characters.

    **Time.** The client takes its timing from :func:`headgate.timing.current_timing` when it is built.
    """

    def __init__(
        self,
        *,
        base_url: str,
        auth: Auth | None = None,
        policy: CallPolicy = _DEFAULT_POLICY,
        http: HttpOptions = _DEFAULT_HTTP,
        observers: Sequence[Observer] = (),
        middleware: Sequence[Middleware] = (),
    ) -> None:
        """Build the transport stack for *base_url*, signing requests with *auth*.

        *policy* configures the rate, retries, the timeouts and the deadline, the breaker, the cache, idempotency keys
        and per-route overrides (:class:`~headgate.CallPolicy`); *http* the network transport,
        headers, redirects, the body cap and cookies (:class:`~headgate.HttpOptions`).

        *observers* receive the client's events (see :mod:`headgate.events`), and *middleware* runs once per attempt,
        in order, inside the retry layer (see :class:`~headgate.Middleware`).

        :raises TypeError: for an argument of the wrong kind: an *auth* that is not a :class:`~headgate.Auth` (a plain
            ``httpx2.Auth`` declares nothing it stamps) or is an upstream ``httpx`` one, *observers* or *middleware*
            that are not a sequence, a middleware that does not declare its credentials or is not async, an observer
            whose ``notify`` is, and a *base_url*, *policy* or *http* that is not the kind it names.
        :raises ValueError: for a *base_url* a call's path cannot be joined onto: one with no scheme or host
            (``"api.example.com"``), a scheme other than http and https, a query or fragment, or a user or password;
            for an ``HttpOptions(headers=)`` header the *auth* sets itself, which would turn the auth off, and an
            *auth* that declares ``Cookie`` beside ``HttpOptions(cookies=True)``, whose jar would; and for an
            *auth* or a middleware that declares ``User-Agent``, ``Content-Type``, an ``Accept`` header or one httpx2
            sets itself (``Host``, ``Connection``, ...) as a credential, which it never is. Also for an
            :class:`~headgate.otel.OpenTelemetryObserver` given in *observers* or in *middleware* alone, naming the
            place it is missing from: the same instance goes in both.
        """
        check_kind("base_url", base_url, str, "the API root, such as 'https://api.example.com/v1'")
        check_base_url(base_url)
        check_kind("policy", policy, CallPolicy, "CallPolicy(...)")
        check_kind("http", http, HttpOptions, "HttpOptions(...)")
        reject_upstream_httpx(auth, what="auth")
        _check_auth(auth)
        observers, middleware = _stack_parts("observers", observers), _stack_parts("middleware", middleware)
        check_middleware(middleware)
        check_observers(observers)
        check_halves(observers, middleware)
        self._policy_off = policy_is_disabled()
        self._policy = policy = _effective_policy(policy, off=self._policy_off)
        self._source = httpx2.URL(base_url).netloc.decode("ascii")  # host, and a port other than the default
        self._timing = current_timing()
        check_timing(auth, self._timing, () if self._policy_off else _shared_clocks(policy))
        registry = _registry_of(policy, self._timing)
        self._breakers = None if registry is None else table_of(registry)
        self._response_check = http.response_check
        self._max_response_bytes = http.max_response_bytes
        self._request_id_headers = http.request_id_headers
        self._timeout = policy.timeout
        self._view_timeout: Timeouts | None = None
        self._emitter = Emitter(observers) if observers else SILENT
        self._view = ROOT_DEFAULTS
        self._owns_pool = True
        self._auth = auth
        # A client built outside every fake network sends on its own, so inside a block its calls refuse (_prepare).
        self._outside_fake = NETWORK_OVERRIDE.get() is None
        self._transport = http.transport
        # Credentials.of checks the auth's declarations, which the refusal of a default header it sets reads.
        credentials = Credentials.of(base_url=base_url, auth=auth, http=http, middleware=middleware)
        refuse_auth_headers(auth, http.headers, option="HttpOptions(headers=)")
        refuse_jar_cookie(auth, cookies=http.cookies)
        lanes = [Lane(route.fragment, *_route_rate(route)) for route in policy.routes]
        self._budgets = budgets = PathBudgets(
            default=policy.rate, lanes=lanes, timing=self._timing, origin=httpx2.URL(base_url).origin
        )
        stack = build_transport_stack(budgets, policy, http, self._timing, credentials, observed=bool(observers))
        self._http_client = build_http_client(
            base_url=base_url, credentials=credentials, http=http, timeout=policy.timeout, transport=stack
        )
        vars(self)[_BUILT] = Built(cache=policy.cache, budgets=budgets, http=self._http_client, breakers=registry)
        # Last, so a client refused above leaves the auth's clock unfixed; check_timing refused a clash before.
        hold_timing(auth, self._timing)
        if (network := NETWORK_OVERRIDE.get()) is not None:
            network.clients.append(self)

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Refuse a subclass: an SDK holds a ``Client`` and calls it."""
        del kwargs
        msg = (
            f"{cls.__name__} cannot subclass Client: hold one instead, as self._http = Client(base_url=...), and call "
            "self._http.get(...)"
        )
        raise TypeError(msg)

    async def __aenter__(self) -> Self:
        """Return the client; leaving the block closes it (a view's block closes nothing, see :meth:`with_options`)."""
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Close the client."""
        await self.aclose()

    async def aclose(self) -> None:
        """Close the connection pool and the transport stack under it; a cache's storage is left to whoever opened it.

        On a view (see :meth:`with_options`) it does nothing: the client the view was made from owns the pool.
        """
        if self._owns_pool:
            await self._http_client.aclose()

    def with_options(self, **options: Unpack[ViewOptions]) -> Self:
        """Return a view of this client whose calls take different defaults; the client itself is unchanged.

        The options are :class:`~headgate.ViewOptions`: ``headers=``, ``timeout=``, ``deadline=``, ``retry=`` and
        ``follow_redirects=``. An option left out keeps the client's (or, on a view of a view, the outer view's). A
        call's own options win over the view's, and the view's over a :class:`~headgate.Route`'s.

        The view shares everything that makes calls cooperate: the connection pool and transport stack, so the rate
        budget and the retry budget; the circuit breakers; the auth and its cached token; the observers. **The client it
        was made from owns the pool**:
        closing a view, or leaving its ``async with`` block, closes nothing, and a view stops working once that client
        is closed.

        :raises ValueError: for a deadline that is not positive and finite, and for a timeout longer than the deadline
            the view's calls run under, since it could never take effect. A deadline shorter than the timeouts is
            accepted: cutting each attempt's timeouts to the time left is what a short deadline is for. Also for
            ``follow_redirects=True`` on a client with a ``response_check``, which no call may follow under, and for
            ``headers=`` that name a header more than once, in any case: a view's headers are merged by name; or one no
            request can carry, a name that is not an HTTP token or a value holding CR, LF or NUL. And for
            ``headers=`` that name a header the client's auth sets itself, which would turn the auth off for every
            call of the view; a call's own ``headers=`` still sends one as the caller's credential.
        :raises TypeError: for a keyword :class:`~headgate.ViewOptions` does not name, for ``headers``, a ``retry``
            or ``follow_redirects`` of the wrong kind, and for ``None`` given to ``headers``, ``timeout`` or
            ``follow_redirects``, which cannot be off.
        """
        check_options("with_options", options, VIEW_KEYS)
        layered = self._view.layered(options)
        refuse_auth_headers(self._auth, options.get("headers") or {}, option="with_options(headers=)")
        if self._response_check is not None and layered.follow_redirects is True:
            msg = f"the client of {self._source} has a response_check=, so no view may follow redirects"
            raise ValueError(msg)
        if (timeout := options.get("timeout")) is not None:
            check_timeout_fits(timeout, self._policy.deadline if layered.deadline is KEEP else layered.deadline)
        view = copy.copy(self)
        # A shallow copy shares the pool and the stack; only the view's own settings differ.
        vars(view).update(
            _view=layered,
            _owns_pool=False,
            _timeout=self._timeout if timeout is None else timeout.over(self._timeout),
            _view_timeout=_layered_timeout(timeout, self._view_timeout),
        )
        return view

    # The verbs.

    async def get[T](
        self,
        url: CallUrl,
        *,
        expect: Reader[T] | Expect[T],
        **options: Unpack[CallOptions],
    ) -> T:
        """Send a GET and read the reply through *expect*. See :class:`Client`.

        A GET takes no ``body=``: it has no meaning there, and the cache keys an entry by its URL alone. A read with a
        body is :meth:`query`.
        """
        call = _Call("GET", url, options)
        return await self._request(call, expect)

    async def delete[T](
        self,
        url: CallUrl,
        *,
        expect: Reader[T] | Expect[T],
        **options: Unpack[RequestOptions],
    ) -> T:
        """Send a DELETE and read the reply through *expect*. See :class:`Client`."""
        call = _Call("DELETE", url, options)
        return await self._request(call, expect)

    async def post[T](
        self,
        url: CallUrl,
        *,
        expect: Reader[T] | Expect[T],
        **options: Unpack[RequestOptions],
    ) -> T:
        """Send a POST and read the reply through *expect*. See :class:`Client`."""
        call = _Call("POST", url, options)
        return await self._request(call, expect)

    async def query[T](
        self,
        url: CallUrl,
        *,
        expect: Reader[T] | Expect[T],
        **options: Unpack[RequestOptions],
    ) -> T:
        """Send a QUERY, the safe and idempotent method that carries a body, and read the reply through *expect*.

        It takes a ``body=`` as :meth:`post` does. Being idempotent, it is re-sent after any retryable failure and may
        be hedged, as a GET is; it is never cached. See :class:`Client`.
        """
        call = _Call("QUERY", url, options)
        return await self._request(call, expect)

    async def put[T](
        self,
        url: CallUrl,
        *,
        expect: Reader[T] | Expect[T],
        **options: Unpack[RequestOptions],
    ) -> T:
        """Send a PUT and read the reply through *expect*. See :class:`Client`."""
        call = _Call("PUT", url, options)
        return await self._request(call, expect)

    async def patch[T](
        self,
        url: CallUrl,
        *,
        expect: Reader[T] | Expect[T],
        **options: Unpack[RequestOptions],
    ) -> T:
        """Send a PATCH and read the reply through *expect*. See :class:`Client`."""
        call = _Call("PATCH", url, options)
        return await self._request(call, expect)

    async def head[T](
        self,
        url: CallUrl,
        *,
        expect: Reader[T] | Expect[T],
        **options: Unpack[CallOptions],
    ) -> T:
        """Send a HEAD and read the reply through *expect*: :data:`~headgate.nothing` for a HEAD read for its status.

        A reader still has the status line and headers, ``Content-Length`` and ``Content-Encoding`` included, so
        ``expect=`` reads a header off a HEAD; the size cap is not applied to a body that does not exist. It takes no
        ``body=``, as :meth:`get` takes none.
        """
        call = _Call("HEAD", url, options)
        return await self._request(call, expect)

    # Streams and pages.

    @overload
    def stream(
        self, url: CallUrl, *, method: Literal["GET", "HEAD"] = "GET", **options: Unpack[EventOptions]
    ) -> contextlib.AbstractAsyncContextManager[Stream]: ...
    @overload
    def stream(
        self,
        url: CallUrl,
        *,
        method: Literal["POST", "PUT", "PATCH", "DELETE", "QUERY"],
        **options: Unpack[StreamOptions],
    ) -> contextlib.AbstractAsyncContextManager[Stream]: ...
    def stream(
        self,
        url: CallUrl,
        *,
        method: Method = "GET",
        **options: Unpack[StreamOptions],
    ) -> contextlib.AbstractAsyncContextManager[Stream]:
        """Send a request, a GET unless *method* says otherwise, and open its 2xx response as a ``Stream``.

        ``async with client.stream("export.csv") as stream:`` then ``async for chunk in
        stream.aiter_bytes():``. The body is never buffered and never capped, and the response is closed when the block
        exits. The call runs through the same stack and failure ladder as a verb, except that:

        * a 2xx is the only success: there is no ``expect=``, and a 3xx raises unless redirects are followed;
        * the client's ``response_check`` runs on the response head, before the block is entered;
        * the deadline bounds opening the stream (every attempt, backoff and the head checks), not reading it, since
          the caller's pace of iteration decides how long the body takes. Once the head has arrived, only the read
          timeout bounds each read, so a call's read timeout may be longer than its deadline; to bound the whole
          stream, wrap the block in ``asyncio.timeout``;
        * a retry covers opening only; a failure while the body arrives raises ``TransportError`` or
          ``ClientTimeoutError`` from the iteration;
        * the origin's circuit breaker is told of the answer at the response head, before the block is entered, so a
          stream that took the half-open probe closes the breaker then; a network failure mid-body counts against the
          origin as one more failure, even when the block catches it;
        * an exception the block raises that is not a ``ClientError`` is the caller's own, even an ``OSError`` or an
          httpx2 error: it propagates unchanged, the breaker is charged nothing for it, and ``CallFinished`` reports
          the status the stream opened with and no error.

        A GET or HEAD stream takes no ``body=``, not even ``None``, as :meth:`get` takes none: ``method="QUERY"`` is the
        read with a body, and a body keyword (``json=``, ``data=``, ...) is told to write it there. Nor does it take an
        ``idempotency_key=``: a GET or HEAD is safe, so a key means nothing on it, and it raises ``TypeError`` at the
        call, as on :meth:`get`. Its options are :class:`~headgate.streaming.EventOptions`, a stream's less the body
        and the key, so the type checker refuses both there too; the other methods take
        :class:`~headgate.streaming.StreamOptions`.

        A server-sent event stream is :meth:`events`, which also resumes one after an event.

        The request goes out when the block is entered. ``async for`` over the call, or ``await`` of it, raises
        ``TypeError`` saying to write ``async with`` and iterate the stream inside the block.
        """
        methods = f"one of {', '.join(map(repr, _METHODS))}"
        check_kind("method", method, str, methods)
        # In any case, upper-cased, as a RetryPolicy holds its methods; in ASCII alone: str.upper() makes S of U+017F.
        if not method.isascii() or method.upper() not in _METHODS:
            msg = f"method= takes {methods} (got {method!r})"
            raise ValueError(msg)
        method = cast("Method", method.upper())
        # The method first, since what a body keyword is told to write depends on it.
        if method in _NO_BODY_STREAM_HINTS:
            check_options("stream", options, _SAFE_STREAM_KEYS, _NO_BODY_STREAM_HINTS[method])
        else:
            check_options("stream", options, STREAM_KEYS, BODY_HINTS)
        check_overrides(options)
        if method in _NO_BODY_STREAM_HINTS and "body" in options:
            msg = f"stream() takes no body= for a {method}: {_NO_STREAM_BODY.format(method=method)}"
            raise TypeError(msg)
        opening = self._streamed(_Call(method, url, options))
        return Opener(opening, "stream", "stream.aiter_bytes(), aiter_lines() or aiter_events()")

    def events(
        self, url: CallUrl, *, last_event_id: str | None = None, **options: Unpack[EventOptions]
    ) -> contextlib.AbstractAsyncContextManager[Stream]:
        """Open a server-sent event stream: a :meth:`stream` GET asking for ``text/event-stream``, with no read limit.

        ``async with client.events("feed") as stream:`` then ``async for event in stream.aiter_events():``. It sends
        ``Accept: text/event-stream`` unless the call's own ``headers=`` name an ``Accept``, and gives each read no
        timeout (``math.inf``) unless the call's ``timeout=`` sets ``read``, since an event stream may be quiet for
        minutes. The deadline bounds opening it, as for any stream.

        ``last_event_id=`` sends ``Last-Event-ID`` (when not empty, and in place of one in ``headers=``), to resume the
        stream after the last event a previous :class:`~headgate.streaming.Stream` saw (its ``last_event_id``), and is
        the new stream's ``last_event_id`` until the server sends an id, as a browser's ``EventSource`` keeps it. Wait
        the last ``reconnect_after`` a stream set first: each stream starts without one.

        A 204 opens a stream without events, whatever its ``Content-Type``: a browser's ``EventSource`` reads it as the
        server saying to stop reconnecting, so a loop that re-opens the stream stops on ``stream.status_code == 204``.

        Its options are :class:`~headgate.streaming.EventOptions`: a stream's, less the body, since a GET has none, and
        less the idempotency key, which a GET, being safe, takes none of: ``idempotency_key=`` raises ``TypeError``, as
        on :meth:`get`. An event stream a POST opens is a :meth:`stream` with ``method="POST"``, read with
        ``aiter_events()``.
        """
        check_options("events", options, EVENT_KEYS, _EVENT_HINTS)
        check_kind("last_event_id", last_event_id, (str, type(None)), "the id of the last event seen, a str, or None")
        if last_event_id is not None:
            check_header_line("last_event_id", last_event_id, "Last-Event-ID")
        # Before the merge below, which would take a list of pairs as headers.
        check_overrides(options)
        # Merged case-insensitively, so Last-Event-ID replaces one however headers= spelled it.
        headers = httpx2.Headers(options.get("headers"))
        headers.setdefault("Accept", _EVENT_STREAM)
        if bool(last_event_id):
            # As UTF-8, as the HTML standard sends it: an event's id is any text, which httpx2 would write as ASCII.
            kept = [(name, value) for name, value in headers.raw if name.lower() != b"last-event-id"]
            headers = httpx2.Headers([*kept, (b"Last-Event-ID", last_event_id.encode())])
        timeout = options.get("timeout")
        options = options.copy()
        options["headers"] = headers
        if timeout is None:
            options["timeout"] = Timeouts(read=math.inf)
        else:
            check_kind("timeout", timeout, Timeouts, "a Timeouts, such as Timeouts(read=5.0)")
            if timeout.read is None:
                options["timeout"] = replace(timeout, read=math.inf)
        # Checked above; stream() would check the headers again, the Last-Event-ID too, which may be any text.
        opening = self._streamed(_Call("GET", url, options), last_event_id)
        return Opener(opening, "events", "stream.aiter_events()")

    @overload
    def paginate[I, P](
        self,
        url: CallUrl,
        *,
        pager: Pager[I, P, None],
        max_pages: int | None = None,
        on_limit: Literal["raise", "stop"] = "raise",
        **options: Unpack[CallOptions],
    ) -> Paginated[I, P]: ...
    @overload
    def paginate[I, P, B](
        self,
        url: CallUrl,
        *,
        payload: B | None,
        pager: Pager[I, P, B],
        max_pages: int | None = None,
        on_limit: Literal["raise", "stop"] = "raise",
        **options: Unpack[CallOptions],
    ) -> Paginated[I, P]: ...
    def paginate[I, P, B](
        self,
        url: CallUrl,
        *,
        payload: B | None = None,
        pager: Pager[I, P, B],
        max_pages: int | None = None,
        on_limit: Literal["raise", "stop"] = "raise",
        **options: Unpack[CallOptions],
    ) -> Paginated[I, P]:
        """Return the pages *pager* follows from *url*, each read through the pager's ``read``, iterated lazily.

        ``async for item in client.paginate(...)`` yields the items of each page in turn; ``.pages()`` yields the
        pages. Each page is a GET (a POST, given ``payload=``) through the whole stack, fetched only when the iteration
        reaches it, and a next-page URL taken from a response is sent as an absolute URL, under the same credential
        and destination rules as any other. The pager carries the reader every page is read with, its ``read`` (a
        :class:`~headgate.Reader` or an ``Expect``). Iterating again starts again from the first page. The call options
        (:class:`~headgate.CallOptions`) apply to every page, as they do to one :meth:`get` (or :meth:`post`).

        A walk of POSTs passes its body as ``payload=``: the raw value the pager rewrites page by page (a
        :class:`~headgate.pagination.BodyCursor` or :class:`~headgate.pagination.BodyOffset` needs the value, not its
        bytes), ``None`` for none. The pager's ``write`` (a flavor's ``writer``, see
        :class:`~headgate.pagination.WritingPager`) encodes it for each page, since the writer belongs to the endpoint,
        like the reader and the pager; a pager without one sends the value as JSON, so it must be builtins, which
        ``paginate`` checks of the first page's. A page
        with a body is then a :meth:`post` in every respect: in particular it is re-sent only when that is safe,
        unless ``retry=`` says otherwise.

        *max_pages* is a page budget: at most that many pages are fetched. When more would follow, the walk raises
        :class:`~headgate.errors.PageLimitError`, since the result is incomplete, or with ``on_limit="stop"`` ends
        there. A walk that ends within the budget is unaffected. The walk is a ``Paginated[I, P]``: its items first.

        :raises ValueError: for a ``max_pages`` below 1, an ``on_limit`` ``str`` that is neither ``"raise"`` nor
            ``"stop"``, ``on_limit="stop"`` without ``max_pages``, a walk its pager refuses
            (:meth:`~headgate.pagination.Pager.first` runs here, once),
            and for a first page with a body and an idempotency key (the policy's header in ``headers=``, the call's,
            a view's or the client's), as one key on pages with different bodies would have the server replay the
            first page's answer. A later page with a body is held to the same rule, and raises from the iteration.
            Also for a pager whose ``read`` declares a redirect (301, 302, 303, 307 or 308) on a walk that follows
            redirects, which would never see one.
        :raises TypeError: for a keyword no call option names, saying what to write instead for ``body=``,
            ``json=``, ``limit=``, ``expect=``, ``pages=`` and ``idempotency_key=`` (a walk's body is ``payload=``, its
            page budget ``max_pages=``, its reader the pager's, its pager ``pager=``, and no page of a walk can carry
            one key); for a ``max_pages`` that is not an ``int``, an ``on_limit`` that is not a ``str``, and for a
            pager whose ``read`` is not a :class:`~headgate.Reader` or an ``Expect``, before the pager runs.
        """
        check_options("paginate", options, CALL_KEYS, _WALK_HINTS)
        check_overrides(options)
        check_page_budget(max_pages, on_limit)
        spec: Expect[P] = _expectation(_page_reader(pager))
        if self._follows(options):
            # Every page's body is builtins or a writer's bytes, so a redirect that sends it again is followed too.
            _refuse_unseen_redirects(spec, "POST" if payload is not None else "GET", replayable=True)
        call_options = options.copy()
        # How a body is sent is the walk's: the pager's writer encodes every page's, whatever request the pager returns.
        write = _page_writer(pager)
        first = first_request(pager, PageRequest(url, call_options.pop("params", None), payload))
        # A page's body cannot carry one fixed key: refused for the first page here, and for a later one (a pager that
        # turns GETs into POSTs) before it is sent.
        fixed_key = self._one_key_for_every_page(call_options)
        if first.payload is not None and fixed_key:
            raise ValueError(_ONE_KEY_FOR_EVERY_PAGE)
        # A pager is a writing one by its class, so the write of a pager of the protocol's shape alone is not used.
        unused = write is None and not isinstance(pager, WritingPager) and getattr(pager, "write", None) is not None
        if first.payload is not None:
            _check_first_post(first.payload, call_options, writes=write is not None, unused_write=unused)
        answers = {status: _paired(read) for status, read in spec.answers.items()}
        paired = with_answers(Expect(_paired(spec.ok), headers=spec.headers, accept=spec.accept), answers)

        # The origin the first page was sent to, once it was: a later page's call headers go there and nowhere else.
        addressed: list[httpx2.Origin] = []

        async def fetch(request: PageRequest[B], encoded: EncodedBody | None) -> tuple[P, httpx2.Response]:
            token = _WALK_ORIGIN.set(addressed[0] if addressed and request is not first else None)
            try:
                page, response = await fetch_page(request, encoded)
            finally:
                _WALK_ORIGIN.reset(token)
            if not addressed:
                addressed.append((response.history[0] if response.history else response).request.url.origin)
            return page, response

        async def fetch_page(request: PageRequest[B], encoded: EncodedBody | None) -> tuple[P, httpx2.Response]:
            page_options = call_options.copy()
            page_options["params"] = request.params
            if request.payload is None:
                return await self.get(request.url, expect=paired, **page_options)
            if fixed_key:
                raise ValueError(_ONE_KEY_FOR_EVERY_PAGE)
            body = _walk_json(request.payload, unused_write=unused) if encoded is None else encoded
            return await self._request(_Call("POST", request.url, _posted(page_options, body)), paired)

        walk = PageWalk(fetch, pager, first, source=self._source, max_pages=max_pages, on_limit=on_limit)
        return Paginated(walk.pages, walk.items_of)

    def _one_key_for_every_page(self, options: CallOptions) -> bool:
        """Return whether every call made with *options* sends one fixed idempotency key.

        The key is fixed by the policy's header among those the call sends: its own ``headers=``, the view's and the
        client's ``HttpOptions(headers=...)``, matched in any case. A walk takes no ``idempotency_key=`` at all.
        """
        keys = self._policy.idempotency
        header = "Idempotency-Key" if keys is None else keys.header
        own = httpx2.Headers(self._view.headers_for(options.get("headers")))
        return header in own or header in self._http_client.headers

    # A call, end to end.

    async def _request[T](self, call: _Call, expect: Reader[T] | Expect[T]) -> T:
        """Send *call* and read the reply through its declared responses.

        Every response passes four layers, in order:

        1. **transport** (:meth:`_exchange`): a transport failure, a surviving 429/5xx, or an open breaker raises;
        2. **response check**: the client's ``response_check`` runs on the final response;
        3. **endpoint**: a status the call declared exactly goes to its reader; any other 2xx to the success reader;
        4. **default**: any other non-2xx raises through :func:`~headgate._failures.status_error`.

        See :meth:`_dispatch` for how the last three read the body.
        """
        if call.method in _NO_BODY_HINTS:
            check_options(call.method.lower(), call.options, CALL_KEYS, _NO_BODY_HINTS[call.method])
        else:
            check_options(call.method.lower(), call.options, REQUEST_KEYS, _BODY_VERB_HINTS)
        check_overrides(call.options)
        spec: Expect[T] = _expectation(expect)
        prepared = self._prepare(call)
        if prepared.follow_redirects:
            _refuse_unseen_redirects(spec, call.method, replayable=prepared.context.get(REPLAYABLE_BODY) is not False)
        cap = call.options.get("max_response_bytes")
        if cap is not None:
            prepared.context.put(MAX_RESPONSE_BYTES, cap)
        explicit = self._view.headers_for(call.options.get("headers"))
        _stamp_headers(prepared.request, explicit, spec.headers)
        if spec.accept is not None:
            _stamp_headers(prepared.request, explicit, {"Accept": spec.accept})
        async with self._reported(prepared):
            async with self._deadline(prepared), self._exchange(prepared) as (streamed, _):
                announce_deprecation(prepared.context, streamed, now=self._timing.wall_clock())
                # The call's cap is for the answers it reads; an undeclared error keeps the client's, so it still
                # raises as its status, not as a body too large for an answer it never asked for.
                answer_cap = cap if streamed.is_success or streamed.status_code in spec.answers else None
                resp = await read_capped(streamed, answer_cap or self._max_response_bytes, self._site(prepared))
            answer = self._dispatch(resp, spec, self._site(prepared))
            # Only now that the reader accepted it may a cached miss be stored.
            await store_accepted(resp)
            return answer

    @contextlib.asynccontextmanager
    async def _streamed(self, call: _Call, last_event_id: str | None = None) -> AsyncGenerator[Stream]:
        """Open *call*'s response as a :class:`~headgate.streaming.Stream` (see :meth:`stream`), after *last_event_id*.

        The exchange is entered under the deadline and left open past it, on the exit stack, so the deadline bounds the
        send and the head checks while the breaker scope and the response last until the caller's block exits.

        The caller's block runs at the ``yield``. What it raises is carried past the exchange in a :class:`_BlockError`,
        out of reach of the exchange's failure mapping, since the stream maps its own network failures as the body
        arrives and anything else is the caller's; it is raised unchanged once the exchange has closed. A
        ``ClientError`` is raised inside the report, as the call's error; any other exception after it, so the call
        reports the exchange it was.
        """
        prepared = self._prepare(call, streamed=True)
        own: Exception | None = None
        async with self._reported(prepared):
            try:
                async with contextlib.AsyncExitStack() as held:
                    streamed, verdict = await self._opened(prepared, held)
                    fail = functools.partial(self._network_failure, prepared, verdict)
                    try:
                        yield OpenStream(streamed, self._site(prepared), fail, last_event_id)
                    except Exception as exc:
                        raise _BlockError(exc) from exc
            except _BlockError as blocked:
                own = blocked.error
            # Raised outside the except clause, so the error keeps its own __context__ rather than the carrier. One
            # another call already reported is that call's, not this stream's.
            if isinstance(own, ClientError) and _REPORTED not in vars(own):
                raise own
        if own is not None:
            raise own

    async def _opened(self, prepared: _Prepared, held: contextlib.AsyncExitStack) -> tuple[httpx2.Response, Verdict]:
        """Send *prepared* under its deadline and check the response head, leaving the exchange open on *held*."""
        async with self._deadline(prepared):
            streamed, verdict = await held.enter_async_context(self._exchange(prepared))
            # The origin answered: settle that now, as a verb would, rather than when the caller's block exits.
            verdict.mark_answered()
            announce_deprecation(prepared.context, streamed, now=self._timing.wall_clock())
            if (refused := _checked(self._response_check, streamed)) is not None:
                head = await self._error_head(prepared, streamed, verdict)
                raise refusal_error(refused, head, self._site(prepared)) from refused
            if not streamed.is_success:
                head = await self._error_head(prepared, streamed, verdict)
                raise status_error(head, self._site(prepared))
            # A stream has no reader: passing the head checks is what accepts it.
            await store_accepted(streamed)
        return streamed, verdict

    async def _error_head(self, prepared: _Prepared, streamed: httpx2.Response, verdict: Verdict) -> httpx2.Response:
        """Read a refused stream's error head, mapping a network failure as the exchange would.

        Mapped here, inside the deadline, so a network ``TimeoutError`` is not taken for the deadline's own.
        """
        try:
            return await read_head(streamed, _STREAM_ERROR_HEAD_BYTES)
        except NETWORK_ERRORS as exc:
            raise self._network_failure(prepared, verdict, exc) from exc

    # Preparing the request.

    def _prepare(self, call: _Call, *, streamed: bool = False) -> _Prepared:
        """Build *call*'s request and stamp its context on it; a *streamed* call's context says so (``STREAMED``).

        A stream's own read timeout may be longer than its deadline, which bounds only opening the stream.

        Raises ``ValueError`` for a t-string value no path segment can hold, a URL with a scheme and no host or a host
        and no scheme (:func:`call_url_text`), a call that would follow redirects on a client with a ``response_check``,
        a ``deadline=`` that is not positive and finite, and an ``idempotency_key=`` beside the key's header in the
        call's own ``headers=``; ``TypeError`` for a URL that is neither a ``str``, a t-string nor an absolute
        ``httpx2.URL``, a ``body=`` that is no ``Body``, and an ``idempotency_key=`` on a GET or a HEAD (a stream's);
        and ``ClientError`` for a URL httpx2 cannot parse.
        Inside a test's ``fake_network`` block, a client built outside every block, on another network than the
        block's, raises :class:`~headgate.testing.UnmatchedRequestError`, so a test's credentials cannot leave for the
        real network; one on a fake of the testing kit's own reaches no network, and sends on it.
        """
        url = call_url_text(call.url)
        route = route_template(call.url) if isinstance(call.url, Template) else None
        log_url = loggable_url(url)
        if (
            self._outside_fake
            and (fake := NETWORK_OVERRIDE.get()) is not None
            and fake.transport is not self._transport
            and type(self._transport) not in OFFLINE_TRANSPORTS
        ):
            msg = (
                f"{call.method} {log_url}: refused to send: this client was built before the fake_network block was "
                f"entered, so it would send on its own network, not the block's {type(fake.transport).__name__}: "
                "build the SDK inside the block"
            )
            raise UnmatchedRequestError(msg)
        options = call.options
        follow = self._follows(options)
        # The per-call half of the constructor's check: the client itself never follows with a response_check.
        if self._response_check is not None and follow:
            msg = f"the client of {self._source} has a response_check=, so no call may follow redirects"
            raise ValueError(msg)
        body = lowered(options.get("body"))
        pairs = wire_pairs(options.get("params") or {})
        try:
            request = self._http_client.build_request(
                call.method,
                url,
                headers=self._view.headers_for(options.get("headers")),
                data=body.data,
                content=body.content,
                files=body.files,
                timeout=httpx_timeout(self._timeout, options.get("timeout")),
            )
            # httpx2 would replace the URL's query with params=: it is kept as written, less the names they give.
            request.url = with_query_pairs(without_query_names(request.url, options.get("params") or {}), pairs)
        except httpx2.InvalidURL as exc:
            raise _invalid_url(exc, CallSite(self._source, call.method, log_url)) from exc
        content_type = body.content_type if body.content_type is not None else _encoded_type(request, body)
        if content_type is not None:
            _stamp_headers(request, self._view.headers_for(options.get("headers")), {"Content-Type": content_type})
        own = options.get("headers") or {}
        if self._view.headers or own:
            request.extensions[EXPLICIT_HEADERS] = ExplicitHeaders(
                origin=_WALK_ORIGIN.get() or request.url.origin,
                view=frozenset(name.lower() for name, _ in self._view.headers),
                call=frozenset(name.lower() for name in own),
            )
        # The absolute URL names the server to an observer (an OpenTelemetry span's url.full) and to a middleware.
        info = CallInfo(method=call.method, url=log_url, template=route, full_url=sanitize_url(str(request.url)))
        # The call's route is matched once, here; every layer reads what it set from the call's context.
        path = url_path(request.url)
        route_policy = match_route(self._policy.routes, path)
        route_options = {} if route_policy is None else route_policy.options
        self._stamp_route_timeout(request, route_options, options.get("timeout"))
        deadline = self._deadline_of(call, route_options)
        if (timeout := options.get("timeout")) is not None:
            # Its kind was checked building the request (httpx_timeout), so a stream's is a Timeouts here.
            check_timeout_fits(replace(timeout, read=None) if streamed else timeout, deadline)
        context = CallContext(info, clock=self._timing.clock, deadline_after=deadline, emitter=self._emitter)
        if streamed:
            context.put(STREAMED, value=True)
        context.follow_redirects = follow
        self._stamp_route(context, call, route_options, path)
        _mark_body(context, body, given=options.get("body") is not None)
        self._stamp_idempotency_key(request, context, options)
        # The cache transport only setdefaults the client's own TTL, so a per-call TTL stamped here wins.
        if "cache_ttl" in options:
            self._refuse_uncached_ttl(request, route_policy, path)
            stamp_ttl(request, options["cache_ttl"])
        context.attach(request)
        return _Prepared(request, context, follow)

    def _refuse_uncached_ttl(self, request: httpx2.Request, route: Route | None, path: str) -> None:
        """Refuse a call's ``cache_ttl=`` when the call is not cached, so the lifetime would be of nothing.

        :raises ValueError: for a client without a cache, a call its *route* keeps out of the cache, and a method or
            path the cache's rules leave out.
        """
        cache = self._policy.cache
        why = None
        if cache is None:
            why = f"the client of {self._source} has no cache: give it CallPolicy(cache=HttpCache(...))"
        elif route is not None and "cache" in route.options:
            why = f"its route ({route.fragment}) keeps its paths out of the cache"
        elif not caches_request(cache, request.method, path):
            why = (
                f"the client's cache stores no {request.method} {path}: its methods= and paths= leave it out; name it "
                "there"
            )
        if why is not None:
            msg = f"cache_ttl= sets a cached response's lifetime, but {why}, or leave cache_ttl= out"
            raise ValueError(msg)

    def _stamp_route_timeout(self, request: httpx2.Request, route: RouteOptions, call: Timeouts | None) -> None:
        """Send *request* with its *route*'s timeout, under the view's and the *call*'s own, over the policy's."""
        if "timeout" not in route:
            return
        under = route["timeout"].over(self._policy.timeout)
        if self._view_timeout is not None:
            under = self._view_timeout.over(under)
        request.extensions["timeout"] = httpx_timeout(under, call).as_dict()

    def _stamp_route(self, context: CallContext, call: _Call, route: RouteOptions, path: str) -> None:
        """Put on *context* what *call*'s *route* sets for every layer below: its retry policy, budget and cache."""
        if (retry := self._retry_of(call, route)) is not None:
            context.put(RETRY_POLICY, retry)
        # Every hop of the call, a redirect's included, spends from the budget its route names.
        context.put(CALL_BUDGET, self._budgets.for_path(path))
        if "cache" in route:
            context.put(UNCACHED, value=True)

    def _deadline_of(self, call: _Call, route: RouteOptions) -> float | None:
        """Return the seconds *call* may take: its own ``deadline=``, else the view's, its *route*'s, the policy's."""
        if "deadline" in call.options:
            deadline = call.options["deadline"]
            check_deadline(deadline)
            return deadline
        if self._view.deadline is not KEEP:
            return self._view.deadline
        if "deadline" in route:
            return route["deadline"]
        return self._policy.deadline

    def _retry_of(self, call: _Call, route: RouteOptions) -> RetryPolicy | None:
        """Return *call*'s own retry policy when it overrides the client's: per call, view or *route*; else ``None``.

        A call's, a view's or a route's ``retry=None`` sends once; the policy's ``None`` is read where the stack is
        built.
        """
        if self._policy_off:
            return SEND_ONCE
        if "retry" in call.options:
            retry = call.options["retry"]
            return SEND_ONCE if retry is None else retry
        if self._view.retry is not KEEP:
            return self._view.retry
        if "retry" in route:
            retry = route["retry"]
            return SEND_ONCE if retry is None else retry
        return None

    def _follows(self, options: CallOptions | RequestOptions | StreamOptions | EventOptions) -> bool:
        """Return whether a call with *options* follows redirects: its own choice, else the view's, the client's."""
        if "follow_redirects" in options:
            return options["follow_redirects"]
        if self._view.follow_redirects is not KEEP:
            return self._view.follow_redirects
        return self._http_client.follow_redirects

    def _stamp_idempotency_key(
        self,
        request: httpx2.Request,
        context: CallContext,
        options: CallOptions | RequestOptions | StreamOptions | EventOptions,
    ) -> None:
        """Put the call's idempotency key on *request* once, before the retry layer, so every attempt carries it.

        The key is the call's ``idempotency_key=``, sent in place of the header a view's or the client's ``headers=``
        set, as a call's own option wins over theirs; else, on a POST or PATCH, a key already in the request's headers,
        kept, or a fresh one from the policy's ``IdempotencyKeys``, marked :data:`~headgate.retry._policy.FRESH_KEY`.

        :raises TypeError: for a factory's key that is not a ``str``. No GET or HEAD gets here with
            ``idempotency_key=``: ``get()``, ``head()`` and their ``stream()`` refuse it at the call.
        :raises ValueError: for an empty or blank key, the caller's or a factory's, and an ``idempotency_key=`` beside
            the key's header in the call's own ``headers=``.
        """
        keys = self._policy.idempotency
        header = "Idempotency-Key" if keys is None else keys.header
        if (key := options.get("idempotency_key")) is not None:
            _check_callers_key(key, header, options.get("headers") or {})
            request.headers[header] = key
        elif keys is not None and request.method in KEYED_METHODS:
            key = keys.factory()
            if not isinstance(key, str):
                msg = f"IdempotencyKeys(factory=...) must return a key, a str (got {named(key)})"
                raise TypeError(msg)
            if not key.strip():
                msg = f"IdempotencyKeys(factory=...) must return a key that is not empty or blank (got {key!r})"
                raise ValueError(msg)
            check_header_value("IdempotencyKeys(factory=...)", key, header)
            if header not in request.headers:
                context.put(FRESH_KEY, value=True)
                request.headers[header] = key
        context.idempotency_key = request.headers.get(header)

    # Around the exchange: events and the deadline.

    @contextlib.asynccontextmanager
    async def _reported(self, prepared: _Prepared) -> AsyncGenerator[None]:
        """Emit ``CallStarted`` and, on the way out, ``CallFinished``; add the call's notes to a ``ClientError``.

        A ``ClientError`` leaving the call takes the call's :attr:`~headgate.ClientError.sent`, whichever layer
        raised it, since what a caller needs to know is whether the call's own request can have left. For the same
        reason it is :attr:`~headgate.ClientError.retryable` only while sending the call again is safe as it stands
        (:meth:`_safe_to_send_again`): a token mint's failure after a send of a POST that may have been processed is
        not, though the token endpoint's own status would be.
        """
        context = prepared.context
        if context.observed:
            context.emit(CallStarted(call=context.info))
        error: str | None = None
        try:
            yield
        except BaseException as exc:
            error = type(exc).__name__
            # Only the first call to report an error notes it: an inner call's error passing through a stream's block.
            if isinstance(exc, ClientError) and _REPORTED not in vars(exc):
                vars(exc)[_REPORTED] = True
                for note in context.notes:
                    exc.add_note(note)
                # What the call's own request sent, whichever layer raised the error: a token mint, a middleware.
                vars(exc)["_sent"] = context.sent
                if exc.retryable and not self._safe_to_send_again(context, prepared.request):
                    vars(exc)["_retryable"] = False
            raise
        finally:
            if context.observed:
                context.emit(
                    CallFinished(
                        call=context.info,
                        status_code=prepared.report.status_code,
                        error=error,
                        attempts=context.attempt,
                        elapsed=context.elapsed(),
                    )
                )

    @contextlib.asynccontextmanager
    async def _deadline(self, prepared: _Prepared) -> AsyncGenerator[None]:
        """Bound the block by the call's deadline, raising ``ClientTimeoutError`` when it passes.

        The deadline is absolute on the client's clock, and the block is cancelled once that clock reads it
        (:func:`~headgate._core.keep_deadline`), so everything in it (rate-budget waits, every attempt and backoff, auth
        hops, the body read) counts. A deadline is a timeout, which sending again later may beat, so the error is
        retryable when sending the call again is safe as it stands (:meth:`_safe_to_send_again`): no send of it may
        have been processed (it waited for a ``max_in_flight`` slot, say, or for its auth to mint, or a 401 or a 307
        answered what it sent), or its method is idempotent, or it carries a key the caller gave it. That is the call's
        state when the deadline passed, wherever it cut (a first attempt, a retry, the body read), not the retry
        policy's verdict on an attempt before.
        """
        deadline = prepared.context.deadline
        if deadline is None:
            yield
            return
        # Every TimeoutError raised inside the block is an OSError the exchange has already mapped onto a
        # ClientError, so one that reaches here is the deadline's own.
        try:
            async with keep_deadline(prepared.context.clock, deadline) as timer:
                prepared.context.put(_DEADLINE_TIMER, timer)
                yield
        except TimeoutError as exc:
            if raised_by_the_flow(exc):
                raise
            context = prepared.context
            if context.progress.dispatched or context.attempt == 0:
                site, unsent = self._site(prepared), ""
            else:
                site, unsent = self._unsent_site(prepared), f", before attempt {context.attempt} was sent"
            msg = f"{site.method} {site.url}: deadline exceeded after {_seconds(context.elapsed())}{unsent}"
            details = site.details()
            details["retryable"] = self._safe_to_send_again(context, prepared.request)
            raise ClientTimeoutError(msg, **details) from None

    # The exchange: one send under the origin's breaker.

    @contextlib.asynccontextmanager
    async def _exchange(self, prepared: _Prepared) -> AsyncGenerator[tuple[httpx2.Response, Verdict]]:
        """Send the request under its origin's circuit breaker; yield the streamed response, and the breaker's verdict.

        The response is closed afterwards. The verdict lets a reader of the body outside this scope charge a network
        failure to the origin (:meth:`_network_failure`).

        The response yielded is anything but a 429 or 5xx: one of those means the retry transport ran out of
        attempts, and it is raised here, so no call can declare either as an answer. A network failure or timeout,
        in the send or in a verb's body read inside the block, becomes ``TransportError`` /
        ``ClientTimeoutError``; an open breaker ``CircuitOpenError``; a rate budget the server paused past the
        call's deadline ``RateLimitError``; and a hop the SSRF guard refused, or an auth's own request (a token mint's
        hop) redirected off its origin, ``ForbiddenDestinationError``.

        The breaker is driven here rather than by a transport layer because this is the only scope that spans both the
        send and the body read. It is keyed on the origin the request is addressed to, so a followed redirect's hops
        are charged to that origin; what it is charged with is decided in :meth:`_sent`. Every transition the call
        causes is emitted as ``BreakerChanged``, and the call's context carries :data:`~headgate._core.BREAKER_GATE`,
        so the retry layer stops re-sending once the breaker refuses.
        """
        context = prepared.context
        breaker = self._breaker_for(prepared.request.url)
        try:
            with breaker.track(self._breaker_listener(breaker, context)) as verdict:
                context.put(BREAKER_GATE, verdict.refused)
                async with self._sent(prepared, verdict) as streamed:
                    yield streamed, verdict
        except BreakerOpenError as exc:
            # Refused unsent, so sending again is safe whatever the method, and admitted once the cooldown has passed.
            details = self._site(prepared).details(retry_after=exc.retry_after)
            details["retryable"] = True
            raise CircuitOpenError(str(exc), **details) from None
        except BudgetBacklogError as exc:
            # Our own pacing, not the provider's: the attempt was never sent (the retry layer withdrew it), and sending
            # the call later will be admitted. A redirect's hop follows the call's own request, which was sent.
            site = self._site(prepared)
            details = site.details(retry_after=exc.retry_after)
            details["retryable"] = self._safe_to_send_again(context, prepared.request)
            if context.sent:
                msg = f"{site.method} {site.url}: {exc}, before attempt {context.attempt + 1} was sent"
            else:
                msg = f"{site.method} {site.url}: never sent: {exc}"
            raise ClientTimeoutError(msg, **details) from None
        except BudgetPausedError as exc:
            # Not the retry policy's call: the budget says when sending again will be admitted. The call got no
            # response, so it carries no status, rather than the one the response that caused the pause had.
            details = self._site(prepared).details(retry_after=exc.retry_after)
            details["retryable"] = self._safe_to_send_again(context, prepared.request)
            raise RateLimitError(str(exc), status_code=None, **details) from None
        except ForbiddenDestinationError as exc:
            if exc.source is not None:
                # An auth's own request redirected off its origin: named for the auth and that request, as it fails.
                raise
            # The SSRF guard refused a hop before it was sent; it names the destination, the site names the call.
            site = self._site(prepared)
            msg = f"{site.method} {site.url}: {exc}"
            raise ForbiddenDestinationError(msg, **site.details()) from None

    @contextlib.asynccontextmanager
    async def _sent(self, prepared: _Prepared, verdict: Verdict) -> AsyncGenerator[httpx2.Response]:
        """Send the request and yield its streamed response, marking *verdict* with what the exchange showed.

        The final status is recorded for ``CallFinished`` as soon as the head arrives. A surviving 429/5xx is raised
        with a bounded head of its body, read here while the response is still a stream. What the origin's breaker is
        charged with:

        * **a failure**: a 5xx this request fetched, whether or not the retry policy re-sends it (a 501 is the origin
          failing to serve the request as surely as a 503), and a network failure or timeout of an attempt handed to
          the network transport. The call's deadline cutting off such an attempt, before its head or mid-body, is such a
          timeout: the deadline, not httpx2's own timeout, is what ends a call to an origin that hangs;
        * **nothing**: a 429 (the origin is up and asked us to slow down, which the rate budget handles); a network
          error of our own side's making, or a redirect loop (:data:`_LOCAL_FAILURES`, and an invalid URL); a network
          error raised before the attempt reached the network transport (a middleware's own ``ConnectError``, a
          signer's ``OSError``, the SSRF guard's lookup of the call's own host in a request hook), which sent nothing;
          a failure on a hop an auth flow made to mint a credential (that is the credential host's failure); and an
          outcome another request's attempt produced (a cache hit, a stored 5xx served from the cache, or a download
          or failure the cache shared from an identical GET, :data:`~headgate.cache._transport.HOST_UNTESTED`), since
          only the request that fetched tested the origin. The caller's task being cancelled, and the deadline passing
          before the attempt reached the network (in a rate-budget wait, a middleware, a token mint) or while the auth
          mints, are nothing too, as is a response a middleware answered without sending the request.
        """
        try:
            streamed = await self._send(prepared)
            prepared.report.status_code = streamed.status_code
            try:
                _charge_response(streamed, verdict, prepared.context)
                if is_transient_status(streamed.status_code):
                    head = await read_head(streamed, _STREAM_ERROR_HEAD_BYTES)
                    raise transient_status_error(head, self._site(prepared))
                yield streamed
            finally:
                # Closing a partly read compressed stream can raise DecodingError; it must not mask the error in flight.
                with contextlib.suppress(httpx2.HTTPError):
                    await streamed.aclose()
        except NETWORK_ERRORS as exc:
            if raised_by_the_flow(exc):
                # The auth flow's own code raised it: no send failed, and nothing judges it as one.
                raise
            error = self._network_failure(prepared, verdict, exc)
            if isinstance(exc, httpx2.LocalProtocolError):
                # Its message, and so its traceback, quotes the header value it refused, usually the credential.
                raise error from None
            raise error from exc
        except asyncio.CancelledError:
            if _cut_off_on_the_wire(prepared.context):
                verdict.mark_failed()
            raise

    async def _send(self, prepared: _Prepared) -> httpx2.Response:
        """Send *prepared*'s request through httpx2, its auth flow and the stack, and return its streamed response.

        An earlier answer of the call's that its auth flow raised a status error on is the call's answer, as if the
        flow had ended on it (:class:`~headgate._auth.CallAnswerError`).
        """
        request = prepared.request
        try:
            return await self._http_client.send(request, stream=True, follow_redirects=prepared.follow_redirects)
        except CallAnswerError as answered:
            return answered.response

    def _network_failure(self, prepared: _Prepared, verdict: Verdict, exc: httpx2.HTTPError | OSError) -> ClientError:
        """Charge the network failure *exc* to the origin on *verdict*, and return the ``ClientError`` it becomes.

        It is retryable as the call stands (:meth:`_reported` holds every error to that), not by the retry layer's
        verdict on the last attempt it judged, which may be an earlier hop's: a request hook's failure on a redirect's
        hop (the SSRF guard's lookup of its host) comes before any attempt of that hop, which wrote nothing. An auth's
        own request, a mint's hop included, is never the call's request, so what it sent leaves the call as it was; its
        failure is charged to the call's origin as a send of the call's would be, when it was addressed there, and to
        no breaker otherwise.
        """
        if (own_failure := mint_hop_failure(exc)) is not None:
            if _charges_the_calls_origin(exc, prepared.request.url.origin):
                verdict.mark_failed()
            return own_failure
        # The attempt that failed is the call's last: a failure raised before it reached the network tested no origin.
        # shortcut: a request hook's failure on a later hop (the SSRF guard's lookup of a redirect target) reads the
        # hop before's progress, so it is charged; mark each hop's progress in the hooks if that matters.
        if prepared.context.progress.dispatched and _network_failure_charges_origin(exc):
            verdict.mark_failed()
        return transport_error(exc, replace(self._site(prepared), retry=None))

    def _breaker_for(self, url: httpx2.URL) -> Breaker:
        """Return *url*'s origin's breaker from the client's registry, or a no-op one when the client has no breaker."""
        return NO_BREAKER if self._breakers is None else self._breakers.breaker_for(url)

    @staticmethod
    def _breaker_listener(breaker: Breaker, context: CallContext) -> Callable[[Transition], None] | None:
        """Return what emits *breaker*'s transitions as ``BreakerChanged`` events, or ``None`` when nobody listens."""
        if not context.observed or not isinstance(breaker, CircuitBreaker):
            return None

        def emit(transition: Transition) -> None:
            context.emit(
                BreakerChanged(
                    origin=breaker.name,
                    previous=transition.previous,
                    state=transition.state,
                    failures=transition.failures,
                    call=context.info,
                )
            )

        return emit

    # Reading the answer.

    def _dispatch[T](self, resp: httpx2.Response, spec: Expect[T], site: CallSite) -> T:
        """Read the final *resp* through the response check, the call's declared responses and the status ladder.

        A ``RefusedError`` from a reader, or raised or returned by the ``response_check``, becomes the ``ClientError``
        its kind names, with the real status. A reader that finds the body is not the shape it expected (a codec's
        ``DecodeError``, or the ``ValueError``, ``LookupError`` or ``TypeError`` hand-written code over
        ``response.json()`` raises, or nesting too deep to parse) on a 2xx raises ``ResponseParseError`` naming the
        status and request line; on a declared non-2xx it falls through to the status ladder, because a declaration
        covers only the body shape it names. A body whose ``Content-Type`` is not the one ``Expect(accept=...)`` asked
        for is such a shape error.
        """
        if (refused := _checked(self._response_check, resp)) is not None:
            raise refusal_error(refused, resp, site) from refused
        read = spec.answers.get(resp.status_code)
        if read is None:
            if not resp.is_success:
                raise status_error(resp, site)
            read = spec.ok
        try:
            if not accepts(spec, resp):
                content_type = resp.headers.get("content-type") or "no Content-Type"
                msg = f"expected {spec.accept}, got {content_type}"
                raise DecodeError(msg)
            return read(resp)
        # The one place a reader's RefusedError is caught: it becomes the ClientError carrying the status the wire sent.
        except RefusedError as refused:
            raise refusal_error(refused, resp, site) from refused
        # Neither error is chained to the reader's: a validation library's error may quote the input it refused (a
        # token, say), which a traceback or logger.exception would repeat.
        except SHAPE_ERRORS as exc:
            # The reader's own hook broke its contract: a TypeError, but the caller's, not the body's.
            if is_reader_misuse(exc):
                raise
            if resp.is_success:
                raise parse_error(exc, resp, site) from None
            raise status_error(resp, site) from None

    def _site(self, prepared: _Prepared) -> CallSite:
        """Return where *prepared*'s call is now, for an error raised about it: the attempt count is read now."""
        context = prepared.context
        info = context.info
        return CallSite(
            self._source,
            info.method,
            info.url,
            context.attempt,
            self._request_id_headers,
            context.get(RETRY_OUTCOME),
            self._timing.wall_clock,
            max_attempts=self._retry_under(context).attempts,
        )

    def _unsent_site(self, prepared: _Prepared) -> CallSite:
        """Return :meth:`_site` for a call whose current attempt never reached the network: it does not count."""
        return replace(self._site(prepared), attempts=prepared.context.attempt - 1)

    def _retry_under(self, context: CallContext) -> RetryPolicy:
        """Return the policy the retry layer runs the call *context* under: its own, else the client's, or SEND_ONCE."""
        return context.get(RETRY_POLICY) or self._policy.retry or SEND_ONCE

    def _safe_to_send_again(self, context: CallContext, request: httpx2.Request) -> bool:
        """Return whether sending *request* again is safe as its call, *context*, stands, after a failure it may cure.

        It is while no send of the call may have been processed (:data:`~headgate.retry._policy.PROCESSED`: none
        reached the server, or a 401, a 307 or a 308 answered what did), whatever its method; once one may have been
        (a 303 answered it, say), only when its method is idempotent or it carries a key the caller gave it
        (``repeatable``).
        """
        unprocessed = context.get(PROCESSED) is not True
        return unprocessed or repeatable(context, request, self._retry_under(context))


def _mark_body(context: CallContext, body: Lowered, *, given: bool) -> None:
    """Say on *context* what the layers below need of a call's *body*: that it was *given*, and if it is one-shot."""
    if given:
        context.put(HAS_BODY, value=True)
    if not body.replayable:
        context.put(REPLAYABLE_BODY, value=False)


def call_url_text(url: object) -> str:
    """Return the text of a call's *url*, which httpx2 joins onto ``base_url``: a t-string rendered, escaped.

    A ``str`` and an absolute ``httpx2.URL`` are taken as they are. :func:`headgate.testing.budget_for` reads a URL
    with it too, so it takes what a call takes.

    A t-string's scheme is its literal text's alone: one a value makes, as ``abc`` in ``t"{oid}:cancel"``, is a path
    segment, so the text is joined as a path, after ``./``, whatever the value holds.

    :raises TypeError: for a URL that is neither a ``str``, a t-string nor an absolute ``httpx2.URL``.
    :raises ValueError: for a t-string value no path segment can hold, a URL with a scheme and no host or a host and
        no scheme, which is neither a path nor an absolute URL, and one whose scheme is neither http nor https
        (:func:`_check_joinable`).
    """
    _check_url(url)
    if not isinstance(url, Template):
        text = str(url)
    elif _SCHEME.match(text := render_path(url)) and not _SCHEME.match(route_template(url)):
        text = f"./{text}"
    _check_joinable(text)
    return text


#: A URL's scheme and its ``:``, as httpx2 reads one; a hole in a route (``{oid}``) holds none of its characters.
_SCHEME: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def _check_url(url: object) -> None:
    """Refuse a call's *url* unless it is a ``str``, a t-string or an absolute ``httpx2.URL``.

    A relative ``httpx2.URL`` is the one escape from escaping a t-string does not make greppable, and every URL a pager
    forwards from the wire is absolute, so it has no other use.

    :raises TypeError: naming what to write instead.
    """
    check_kind("url", url, (str, Template, httpx2.URL), "a literal str, a t-string or an absolute httpx2.URL")
    if isinstance(url, httpx2.URL) and not url.is_absolute_url:
        msg = (
            "a relative httpx2.URL skips escaping: write a t-string, t'items/{uid}', or {fragment:raw} for a "
            f"pre-built fragment (got {loggable_url(str(url))!r})"
        )
        raise TypeError(msg)


#: What a call's URL takes, for the refusal of one that is neither a path nor an absolute URL.
_JOINABLE: Final = "url= takes a path, joined onto base_url, or an absolute http or https URL"


def _check_joinable(text: str) -> None:
    """Refuse a call URL, *text*, with a scheme and no host, neither a path nor an absolute URL, or another scheme.

    httpx2 joins every URL without a host onto ``base_url``, less its scheme: ``mailto:ops@api.example`` went to
    ``base_url``'s ``ops@api.example``, and ``ops:cancel`` (a first segment holding a ``:``) to its ``cancel``. And it
    speaks http and https alone: ``ftp://files.example/x`` reached the network transport, which failed it as a
    ``TransportError``. And it joins ``//evil.example/x``, a host and no scheme, onto ``base_url``'s origin, less the
    host. One httpx2 cannot parse is left to the request's build, which raises it.

    :raises ValueError: naming the URL and its scheme, and what to write instead.
    """
    if text.startswith("//"):
        msg = (
            f"{_JOINABLE} (got {loggable_url(text)!r}, which has a host and no scheme): give an absolute URL its "
            "scheme, as 'https://api.example/items', and start a path with one '/'"
        )
        raise ValueError(msg)
    if ":" not in text:  # no scheme can be there
        return
    try:
        url = httpx2.URL(text)
    except httpx2.InvalidURL:
        return
    if not url.scheme:
        return
    if not url.host:
        msg = (
            f"{_JOINABLE} (got {loggable_url(text)!r}, which has the scheme {url.scheme!r} and no host): give an "
            "absolute URL its host, as 'https://api.example/items', and write a path whose first segment holds a ':' "
            "after './', as './ops:cancel'"
        )
        raise ValueError(msg)
    if url.scheme not in {"http", "https"}:
        msg = f"{_JOINABLE} (got {loggable_url(text)!r}, which has the scheme {url.scheme!r}): headgate speaks HTTP"
        raise ValueError(msg)


def _check_callers_key(key: str, header: str, own: Mapping[str, str]) -> None:
    """Refuse the caller's idempotency *key* when blank, or beside the key's *header* in the call's *own*.

    :raises ValueError: for an empty or blank key, and one beside *header* in *own*, in any case: two spellings of one
        key, of which one was dropped.
    """
    if not key.strip():
        msg = f"idempotency_key= takes a key that is not empty or blank (got {key!r})"
        raise ValueError(msg)
    if any(name.lower() == header.lower() for name in own):
        msg = (
            f"idempotency_key= and headers= both set {header}: give the key once, as idempotency_key= or in headers=, "
            "not both"
        )
        raise ValueError(msg)


def _check_auth(auth: object) -> None:
    """Refuse an *auth* that is not a :class:`~headgate.Auth`, whose credentials the guard could not know to withhold.

    A subclass is required, not ``isinstance``: ``Auth.register`` makes a virtual subclass that declares nothing. So
    is a class that went through ``Auth.__init_subclass__``, which a base that skips ``super()`` cuts off.

    :raises TypeError: naming its class and what to write instead.
    """
    if auth is not None and Auth not in type(auth).__mro__:
        msg = (
            f"auth= takes a headgate.Auth, which declares what it stamps (got {type(auth).__qualname__}): subclass "
            "headgate.Auth, or use StaticHeaderAuth, and declare the headers and query parameters it sets in "
            "credential_headers and credential_params"
        )
        raise TypeError(msg)
    if isinstance(auth, Auth) and not was_checked(auth):
        msg = (
            f"auth= takes a headgate.Auth whose class was checked when it was defined, and {type(auth).__qualname__} "
            "was not checked when it was defined: a base class's __init_subclass__ skips super().__init_subclass__(), "
            "so its subclasses escape the checks of what they stamp and how their hooks are written. Call "
            "super().__init_subclass__(**kwargs) there"
        )
        raise TypeError(msg)


def _shared_clocks(policy: CallPolicy) -> Iterator[tuple[str, Clock]]:
    """Yield what *policy* shares with other clients, named by the option it was given as, with the clock it runs on."""
    rates = [policy.rate, *(route.options.get("rate") for route in policy.routes)]
    for rate in rates:
        if isinstance(rate, RateBudget):
            yield "RateBudget given as rate=", pacer_of(rate).clock
    if isinstance(policy.breaker, BreakerRegistry):
        yield "BreakerRegistry given as breaker=", table_of(policy.breaker).clock
    retries = [policy.retry, *(route.options.get("retry") for route in policy.routes)]
    for retry in retries:
        if retry is not None and isinstance(retry.budget, RetryBudget):
            yield "RetryBudget given as a RetryPolicy's budget=", ledger_of(retry.budget).clock


def _layered_timeout(over: Timeouts | None, under: Timeouts | None) -> Timeouts | None:
    """Return the phases *over* sets laid over *under*'s, either of which may be ``None`` for none."""
    if over is None or under is None:
        return under if over is None else over
    return over.over(under)


def _route_rate(route: Route) -> tuple[Rate | RateBudget | None, bool]:
    """Return the rate *route* sets, and whether it sets one; ``None`` paces nothing of the route's own."""
    options = route.options
    return (options["rate"], True) if "rate" in options else (None, False)


def _stack_parts[T](name: str, parts: Sequence[T]) -> tuple[T, ...]:
    """Return a client's ``observers`` or ``middleware``, *parts*, as a tuple.

    :raises TypeError: for a lone object or a ``str`` where a sequence of them goes, and for an upstream-httpx object.
    """
    try:
        items = None if isinstance(parts, str) else tuple(parts)
    except TypeError:  # A lone observer or middleware, which an untyped caller may pass.
        items = None
    if items is None:
        msg = f"{name}= takes a sequence, such as a tuple, of them (got {type(parts).__name__})"
        raise TypeError(msg)
    check_hooks(name, items)
    return items


def _effective_policy(policy: CallPolicy, *, off: bool) -> CallPolicy:
    """Return the policy a client built now runs: *policy*, less retries and the breaker when call policy is *off*.

    The rate budget checks for call policy being off itself, when it is built.
    """
    return replace(policy, retry=None, breaker=None) if off else policy


def _registry_of(policy: CallPolicy, timing: Timing) -> BreakerRegistry | None:
    """Return the registry a client's breakers live in: the shared one it is given, else one of its own on *timing*."""
    breaker = policy.breaker
    if breaker is None or isinstance(breaker, BreakerRegistry):
        return breaker
    # A registry reads the current timing when it is built: this one is built on the client's.
    with timing_override(timing):
        return BreakerRegistry(breaker)


def _encoded_type(request: httpx2.Request, body: Lowered) -> str | None:
    """Return the ``Content-Type`` httpx2 encoded a ``Form`` or ``Multipart`` body with; ``None`` for others.

    httpx2 sets it only under the client's default, so a client-wide ``Content-Type`` would replace it (and a multipart
    body would lose its boundary).
    """
    if not (bool(body.data) or bool(body.files)):
        return None
    # httpx2's multipart stream names its boundary; any other data= body is form-encoded.
    multipart = getattr(request.stream, "content_type", None)
    return multipart if isinstance(multipart, str) else "application/x-www-form-urlencoded"


def _stamp_headers(request: httpx2.Request, explicit: Mapping[str, str] | None, headers: Mapping[str, str]) -> None:
    """Send *headers* on *request*, each over the client's default but never over an *explicit* one.

    *explicit* is what the call and its view set in ``headers=``. The headers stamped this way are the ones the call's
    own declarations imply: its body's ``Content-Type``, and its ``Expect``'s ``headers`` and ``accept``.
    """
    taken = set() if explicit is None else {name.lower() for name in explicit}
    for name, value in headers.items():
        if name.lower() not in taken:
            request.headers[name] = value


def _charge_response(response: httpx2.Response, verdict: Verdict, context: CallContext) -> None:
    """Mark *verdict* with what *response* says about its origin (see :meth:`Client._sent`).

    A response another request's attempt produced (a cache hit, a stored response, a shared download) or that never
    reached the network (a middleware's own answer) is untested; a 5xx this request fetched itself is a failure; a 429
    is neither, since the origin is up and asked us to slow down.
    """
    # shortcut: hedges share one progress record, so a hedge still queued in the rate budget when the first send answers
    # makes that answer read as unsent (charged nothing); mark sent responses in MiddlewareTransport if that matters.
    if not context.progress.dispatched or host_untested(response) or served_from_cache(response):
        verdict.mark_untested()
    elif response.status_code >= httpx2.codes.INTERNAL_SERVER_ERROR:
        verdict.mark_failed()


def _network_failure_charges_origin(exc: Exception) -> bool:
    """Return whether a network failure is the origin's, to charge its breaker with (see :meth:`Client._sent`).

    Not when it is of our own side's making or a redirect loop (:data:`_LOCAL_FAILURES`), or was shared by the cache
    from another request's attempt. An auth's own request's is judged by :func:`_charges_the_calls_origin`.
    """
    return not (isinstance(exc, _LOCAL_FAILURES) or host_untested(exc))


def _charges_the_calls_origin(exc: httpx2.HTTPError | OSError, origin: httpx2.Origin) -> bool:
    """Return whether an own request's failure *exc* is charged to *origin*'s breaker, the call's, as its send would be.

    Only an own request addressed to that origin is: a 5xx it was answered with, raised as its failure, or a network
    failure once it reached the network. One to another origin, a token host, says nothing of the call's.
    """
    request = hop_request(exc)
    if request is None or request.url.origin != origin:
        return False
    if isinstance(exc, httpx2.HTTPStatusError):
        return exc.response.status_code >= httpx2.codes.INTERNAL_SERVER_ERROR
    # The own request's context, which the retry layer gave it, says whether its last attempt reached the network.
    sent = CallContext.find(request)
    return sent is not None and sent.progress.dispatched and _network_failure_charges_origin(exc)


def _seconds(seconds: float) -> str:
    """Return *seconds* as an error message writes them: to the hundredth, without trailing zeros, with an ``s``.

    Never in scientific notation, which ``:g`` falls into from 1000 s on.
    """
    return f"{f'{seconds:.2f}'.rstrip('0').rstrip('.')}s"


def _cut_off_on_the_wire(context: CallContext) -> bool:
    """Return whether the call's own deadline fired while its attempt was on the network (see ``_sent``).

    The deadline's timer says whether the cancellation is its own rather than the caller's; the attempt was on the
    network once it was handed to the network transport, unless the auth flow was minting (that is the credential
    host's time). It counts only when the call first went to the network with at least half its deadline left.
    """
    timer = context.get(_DEADLINE_TIMER)
    if timer is None or not timer.expired() or not context.progress.dispatched or context.get(MINTING) is True:
        return False
    # A call whose first send went out with less than half the deadline left, the rest spent on the client's own side
    # (a rate-budget turn, a middleware, a mint), gave the origin the lesser part: its cut proves too little. The time
    # its attempts spent on the network after that, retries and hedges, was the origin's.
    left, deadline = context.earliest_send_left, context.deadline
    return left is not None and deadline is not None and 2 * left >= deadline - context.started_at


def _checked(check: ResponseCheck | None, resp: httpx2.Response) -> RefusedError | None:
    """Run the client's *check* on *resp*, treating a ``RefusedError`` it raises like one it returns.

    :raises TypeError: for a check that returns anything but a ``RefusedError`` or ``None``: a coroutine, what a plain
        check hands on from an ``async def`` it calls, is closed unrun first. ``HttpOptions`` refuses an ``async def``
        check where it is built.
    """
    if check is None:
        return None
    try:
        refused: object = check(resp)
    except RefusedError as raised:
        return raised
    if not isinstance(refused, RefusedError | None):
        if isinstance(refused, Coroutine):
            refused.close()  # nothing awaits it, so Python would warn that it never was
        msg = f"response_check= returns a RefusedError, or None to accept the response (got {named(refused)})"
        raise TypeError(msg)
    return refused


#: The statuses a client follows as redirects, so an ``Expect`` on a call that follows them never reads one.
_FOLLOWED: Final = frozenset({301, 302, 303, 307, 308})


def _refuse_unseen_redirects[T](spec: Expect[T], method: str, *, replayable: bool) -> None:
    """Refuse *spec*, read by a *method* call that follows redirects, when it declares a redirect that call never sees.

    Every redirect is followed, but one that would send a one-shot body again (a 307 or 308, say, when the body is
    not *replayable*), which reaches the call as its answer instead (see
    :func:`~headgate._redirects.refuse_unreplayable_redirect`).

    :raises ValueError: naming the statuses, and saying to pass ``follow_redirects=False``.
    """
    followed = (
        status
        for status in spec.answers
        if status in _FOLLOWED and (replayable or redirect_method(method, status) != method)
    )
    if unseen := sorted(followed):
        statuses = ", ".join(map(str, unseen))
        verb = "is" if len(unseen) == 1 else "are"
        msg = (
            f"{statuses} {verb} declared on this Expect, but the call follows redirects, so it never sees one: pass "
            "follow_redirects=False to read it"
        )
        raise ValueError(msg)


def _expectation[T](expect: Reader[T] | Expect[T]) -> Expect[T]:
    """Return *expect* as an ``Expect``: itself, or one whose success reader it is.

    :raises TypeError: for an *expect* that is neither, such as a model class, saying to write its reader, a bare
        function, or ``None``, saying to write ``nothing``.
    """
    if not isinstance(expect, Reader | Expect):
        hint = "pass expect=nothing for a response whose body is ignored" if expect is None else reader_hint(expect)
        msg = f"expect= takes a Reader or an Expect (got {named(expect)})" + ("" if hint is None else f": {hint}")
        raise TypeError(msg)
    return expect if isinstance(expect, Expect) else Expect(expect)


def _page_reader[I, P, B](pager: Pager[I, P, B]) -> Reader[P] | Expect[P]:
    """Return the reader *pager* reads its pages with, its ``read``.

    :raises TypeError: for a pager without callable ``first``, ``page_items`` and ``next_page``, naming the first it
        lacks; and for one with no ``read``, or a ``read`` that is neither a :class:`~headgate.Reader` nor an
        ``Expect``, naming what it got.
    """
    if missing := next((name for name in _PAGER_METHODS if not callable(getattr(pager, name, None))), None):
        msg = (
            f"pager= takes a Pager, such as Cursor(reader(Page), items=..., next=..., param=...) (got "
            f"{type(pager).__name__}, which has no {missing})"
        )
        raise TypeError(msg)
    read: object = getattr(pager, "read", None)
    if not isinstance(read, Reader | Expect):
        got = "no read" if read is None else f"a read of {named(read)}"
        msg = (
            f"paginate()'s pager reads each page with its read, a Reader or an Expect (the {type(pager).__name__} has "
            f"{got}): pass the page reader first, as in Cursor(reader(Page), items=..., next=..., param=...)"
        )
        raise TypeError(msg)
    return cast("Reader[P] | Expect[P]", read)


def _page_writer[I, P, B](pager: Pager[I, P, B]) -> Writer[B] | None:
    """Return the writer *pager* encodes each page's body with: a writing pager's ``write``, else ``None``.

    :raises TypeError: for a :class:`~headgate.pagination.WritingPager` with no ``write``.
    """
    if not isinstance(pager, WritingPager):
        return None
    if not hasattr(pager, "write"):
        msg = (
            f"paginate()'s pager is a WritingPager, so it encodes each page's body with its write (the "
            f"{type(pager).__name__} has none): give it write, a flavor's writer, or None for a body of builtins sent "
            "as JSON"
        )
        raise TypeError(msg)
    return pager.write


def _check_first_post(payload: object, options: CallOptions, *, writes: bool, unused_write: bool) -> None:
    """Refuse, where a walk of POSTs is made, what its first page would raise.

    That is a *payload* JSON cannot encode when the pager *writes* none, and a ``cache_ttl``.

    :raises TypeError: for a payload that is not builtins (see :func:`_walk_json`).
    :raises ValueError: for a ``cache_ttl``, since no cache stores a POST.
    """
    if not writes:
        _walk_json(payload, unused_write=unused_write)
    if "cache_ttl" in options:
        raise ValueError(_UNCACHED_PAGE)


def _posted(options: CallOptions, body: Body) -> RequestOptions:
    """Return a walk's *options* for a page sent as a POST of *body*: a read's options, less ``cache_ttl``.

    :raises ValueError: for a ``cache_ttl``, since no cache stores a POST.
    """
    if "cache_ttl" in options:
        raise ValueError(_UNCACHED_PAGE)
    posted: dict[str, object] = {**options, "body": body}
    return cast("RequestOptions", posted)


#: What a walk's payload of builtins takes, and what to write instead of another, when its pager has no write.
_NO_WRITE: Final = (
    "paginate() sends payload= as JSON, since its pager has no write, so it takes builtins",
    "write payload=to_builtins(value), or give the pager write=writer(Type)",
)

#: The same, when the pager has a write of its own that is not used, since it is not a WritingPager.
_UNUSED_WRITE: Final = (
    (
        "paginate() sends payload= as JSON, which takes builtins, since its pager has a write but is not a "
        "WritingPager, so the write is not used"
    ),
    "subclass headgate.pagination.WritingPager, whose write encodes each page's body",
)


def _walk_json(payload: object, *, unused_write: bool) -> EncodedBody:
    """Return a walk's *payload*, which its pager has no writer for, as JSON, refused in a walk's words.

    *unused_write* says the pager has a ``write`` of its own, which is not used, since it is not a ``WritingPager``.

    :raises TypeError: for a payload that is not builtins: what a ``Json`` says to write names ``body=``, which a walk
        does not take.
    :raises ValueError: for one holding ``NaN`` or an infinity.
    """
    takes, instead = _UNUSED_WRITE if unused_write else _NO_WRITE
    return EncodedBody(encoded_json(payload, subject="paginate()'s payload=", takes=takes, instead=instead))


def _paired[T](read: Reader[T]) -> Reader[tuple[T, httpx2.Response]]:
    """Return a reader that returns what *read* reads together with the response, for a pager to read headers from."""

    def _read(resp: httpx2.Response, /) -> tuple[T, httpx2.Response]:
        return read(resp), resp

    return Reader(_read, name=f"paired {read!r}")


def _invalid_url(exc: httpx2.InvalidURL, site: CallSite) -> ClientError:
    """Build the ``ClientError`` for a URL httpx2 rejected, naming it and httpx2's reason, both bounded."""
    return ClientError(f"invalid URL {site.url}: {shorten(str(exc))}", **site.details())
