# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The option objects a :class:`~headgate.Client` is configured with, beyond its URL and auth.

* :class:`CallPolicy`: what the stack does with every call (its rate, retries, the timeouts and the deadline they are
  checked against, the breaker, the cache, idempotency keys, per-route overrides).
* :class:`HttpOptions`: how a request is sent and its response read (the network transport and its TLS, pool and proxy,
  headers, redirects, the body cap, cookies).
* :class:`Timeouts`, :class:`IdempotencyKeys` and :class:`Route`, the values those hold.

Every one is frozen and slotted, takes its options as keywords (a :class:`Route` takes its fragment first, by position),
validates on construction so a bad configuration fails where it is written, and freezes the collections it is given.
"""

import functools
import inspect
import math
import re
import ssl
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from typing import ClassVar, Final, Unpack, cast, final, override

import httpx2

# A closed TypedDict (PEP 728) refuses a keyword it does not name, so a stray or misspelled option is a type error.
from typing_extensions import TypedDict

from headgate._body import DEFAULT_MAX_RESPONSE_BYTES
from headgate._core import (
    HEADERS_WANTED,
    callable_name,
    check_callable,
    check_collection,
    check_default_headers,
    check_fragment,
    check_header_name,
    check_header_value,
    check_int,
    check_kind,
    check_names,
    check_not_letters,
    check_number,
    check_options,
    named,
    origin_of,
    origin_text,
    path_has_fragment,
    path_segments,
    refuse_none,
    refuse_undeclarable,
    sealed,
    segments_hold,
)
from headgate._core._time import Described, check_async, is_async
from headgate._failures import DEFAULT_REQUEST_ID_HEADERS, shorten
from headgate._responses import ResponseCheck
from headgate._url import hide_userinfo
from headgate.breaker._policy import BreakerPolicy
from headgate.breaker._registry import BreakerRegistry
from headgate.cache._policy import HttpCache
from headgate.ratelimit._budget import RateBudget
from headgate.ratelimit._rate import Rate
from headgate.retry._policy import RetryPolicy
from headgate.security import AddressCheck, Resolver, forbidden_reason

__all__ = [
    "DEFAULT_LIMITS",
    "KEYED_METHODS",
    "CallPolicy",
    "HttpOptions",
    "IdempotencyKeys",
    "Route",
    "RouteOptions",
    "SecurityOptions",
    "Timeouts",
    "check_base_url",
    "check_deadline",
    "check_hooks",
    "check_middleware",
    "check_observers",
    "check_timeout_fits",
    "httpx_timeout",
    "match_route",
    "reject_upstream_httpx",
]

#: The connection pool of the default network transport: 10 connections, 5 kept alive. The rate budget is the
#: throttle; the pool only has to be wide enough never to bind first, and at 300 ms per request 10 connections sustain
#: ~33 req/s. A client budgeted above that passes wider ``limits``.
DEFAULT_LIMITS: Final = httpx2.Limits(max_connections=10, max_keepalive_connections=5)

#: The proxy URL schemes httpx2 can speak (``socks5`` through the ``httpx2[socks]`` extra).
_PROXY_SCHEMES: Final = frozenset({"http", "https", "socks5", "socks5h"})

#: The schemes a trusted origin may name.
_ORIGIN_SCHEMES: Final = frozenset({"http", "https"})


def reject_upstream_httpx(value: object, *, what: str) -> None:
    """Raise ``TypeError`` when *value* comes from upstream ``httpx``, which headgate does not support.

    An ``httpx`` transport, auth or event hook passes no ``isinstance`` check against httpx2's classes but fails later
    and obscurely, so the mistake is named where it is made: by the module of any class in the value's MRO, or of the
    value itself for a function.
    """
    modules = [cls.__module__ for cls in type(value).__mro__]
    modules.append(str(getattr(value, "__module__", "")))
    if any(module == "httpx" or module.startswith("httpx.") for module in modules):
        msg = (
            f"{what} is an upstream httpx object ({type(value).__qualname__}); headgate is built on httpx2, so pass "
            f"the httpx2 equivalent"
        )
        raise TypeError(msg)


def _check_positive(name: str, value: float) -> None:
    """Raise ``ValueError`` unless *value* is a positive number (NaN is not)."""
    if not value > 0:
        msg = f"{name} must be > 0 (got {value})"
        raise ValueError(msg)


def check_deadline(deadline: float | None) -> None:
    """Raise ``ValueError`` unless *deadline* is ``None`` or a positive, finite number of seconds (NaN is not).

    The one check for every place a deadline is set: the policy, a route, a view and a call.

    :raises TypeError: for a *deadline* that is neither a number nor ``None``, a ``bool`` included.
    """
    if isinstance(deadline, bool) or not isinstance(deadline, int | float | None):
        check_kind("deadline", deadline, (), "seconds, or None for no deadline")
    if deadline is not None and not (deadline > 0 and math.isfinite(deadline)):
        msg = f"deadline must be > 0 and finite, or None (got {deadline})"
        raise ValueError(msg)


#: The timeout phases, in the order ``httpx2.Timeout`` names them.
_PHASES: Final = ("connect", "read", "write", "pool")


class _FixedDefault(type):
    """The class of :class:`Timeouts`, which keeps ``Timeouts.DEFAULT`` as it was set: no assignment, no deletion.

    A new default would reach every client the process builds after it, a hidden global; ty refuses the assignment
    too, since the attribute is final.
    """

    @override
    def __setattr__(cls, name: str, value: object) -> None:
        _refuse_new_default(name)
        super().__setattr__(name, value)

    @override
    def __delattr__(cls, name: str) -> None:
        _refuse_new_default(name)
        super().__delattr__(name)


def _refuse_new_default(name: str) -> None:
    """Raise ``AttributeError`` when *name*, an attribute of :class:`Timeouts` being set or deleted, is ``DEFAULT``."""
    if name == "DEFAULT":
        msg = (
            "Timeouts.DEFAULT is fixed: every client the process builds would take a new one, so set a client's own "
            "with CallPolicy(timeout=Timeouts(...)), and a call's with timeout="
        )
        raise AttributeError(msg)


@final
@sealed("set connect, read, write and pool, which are all the client reads")
@dataclass(frozen=True, slots=True, kw_only=True)
class Timeouts(metaclass=_FixedDefault):
    """Per-phase timeouts in seconds: obtaining a connection from the pool, connecting, writing, reading.

    A phase left ``None`` takes its value from the layer beneath: a call's from its view's or its client's, and a
    client's from :attr:`Timeouts.DEFAULT` (connect 10 s, read 30 s, write 10 s, pool 15 s). So
    ``timeout=Timeouts(read=300.0)`` lengthens the read timeout and keeps every other phase as it was. A phase set to
    ``math.inf`` has no limit of its own: under a deadline it gets the time the deadline leaves, as a phase with no
    limit does in httpx2.
    """

    #: The timeouts of every phase a client leaves unset. ``timeout.over(Timeouts.DEFAULT)`` is what *timeout*
    #: resolves to on a client, every phase set: what a deadline computed from the timeouts reads. A class attribute,
    #: not a field, and fixed: assigning or deleting it raises ``AttributeError``.
    DEFAULT: ClassVar[Final[Timeouts]]

    connect: float | None = None
    read: float | None = None
    write: float | None = None
    pool: float | None = None

    def __post_init__(self) -> None:
        """Refuse a timeout that is not a number, a ``bool`` included, or not positive."""
        for name, value in _set_phases(self):
            check_number(name, value, "seconds, a number, or None to inherit")
            _check_positive(name, value)

    def over(self, base: Timeouts) -> Timeouts:
        """Return *base* with the phases this sets in place of its own; ``TypeError`` for a *base* not a Timeouts."""
        check_kind("base", base, Timeouts, _TIMEOUTS_WANTED)
        return replace(base, **dict(_set_phases(self)))


def _set_phases(timeouts: Timeouts) -> list[tuple[str, float]]:
    """Return the phases *timeouts* sets, with their timeouts, in ``httpx2.Timeout``'s order."""
    return [(name, value) for name in _PHASES if (value := getattr(timeouts, name)) is not None]


# Set past the class's refusal, and the type checker's: an instance cannot be built in its own class body.
type.__setattr__(Timeouts, "DEFAULT", Timeouts(connect=10.0, read=30.0, write=10.0, pool=15.0))


#: What a ``timeout=`` takes, for :func:`check_kind`'s message, and how a phase has no limit, for a refusal of None.
_TIMEOUTS_WANTED: Final = "a Timeouts, such as Timeouts(read=5.0)"
_NO_LIMIT: Final = "set a phase to math.inf for no limit"


def httpx_timeout(client: Timeouts, call: Timeouts | None = None) -> httpx2.Timeout:
    """Return the ``httpx2.Timeout`` for a request: the *call*'s phases over the *client*'s, over the defaults.

    :raises TypeError: for a *call* timeout that is not a :class:`Timeouts`.
    """
    if call is None:
        return _client_timeout(client)
    check_kind("timeout", call, Timeouts, _TIMEOUTS_WANTED)
    return _as_httpx(call.over(client.over(Timeouts.DEFAULT)))


@functools.lru_cache(maxsize=64)
def _client_timeout(client: Timeouts) -> httpx2.Timeout:
    """Return *client*'s ``httpx2.Timeout``, cached: every call without a ``timeout=`` of its own sends it.

    Sharing one is safe, since httpx2 copies the ``Timeout`` it is handed.
    """
    return _as_httpx(client.over(Timeouts.DEFAULT))


def _as_httpx(resolved: Timeouts) -> httpx2.Timeout:
    """Return *resolved*, every phase set, as an ``httpx2.Timeout``, a phase with no limit (``math.inf``) as ``None``.

    Every phase is set here, so ``None`` means no limit to httpx2, never "inherit".
    """
    return httpx2.Timeout(
        connect=_limit(resolved.connect),
        read=_limit(resolved.read),
        write=_limit(resolved.write),
        pool=_limit(resolved.pool),
    )


def _limit(seconds: float | None) -> float | None:
    """Return *seconds* as httpx2 takes a phase's limit: ``None`` for no limit."""
    return None if seconds == math.inf else seconds


def check_timeout_fits(timeout: Timeouts, deadline: float | None) -> None:
    """Refuse a *timeout* someone set that is longer than the *deadline* it runs under, since it could never apply.

    Only the phases *timeout* sets are checked, so a short deadline over the default timeouts stays valid: there the
    deadline cuts each attempt's timeouts, as meant.

    :raises TypeError: for a *timeout* that is not a :class:`Timeouts`.
    :raises ValueError: naming the phase, its timeout and the deadline.
    """
    check_kind("timeout", timeout, Timeouts, _TIMEOUTS_WANTED)
    if deadline is None:
        return
    for name, limit in _set_phases(timeout):
        # No limit under a deadline is the deadline, which cuts it as it cuts a phase left unset.
        if deadline < limit < math.inf:
            msg = (
                f"{name} timeout {limit:g}s is longer than the {deadline:g}s deadline it runs under, so it can never "
                f"take effect: raise the deadline (CallPolicy(deadline=...) or deadline=), or lower the timeout"
            )
            raise ValueError(msg)


def _uuid4_text() -> str:
    """Return a random UUID as text."""
    return str(uuid.uuid4())


#: The keys :class:`IdempotencyKeys` makes when given no factory: random UUIDs, as text.
_RANDOM_UUIDS: Final = Described(_uuid4_text, "str(uuid.uuid4())")


@final
@sealed("set header and factory, which are all the client reads")
@dataclass(frozen=True, slots=True, kw_only=True)
class IdempotencyKeys:
    """Stamp a fresh idempotency key on every POST and PATCH a client sends, once per call, under ``header``.

    The key is stamped before the retry layer, so every attempt of one call carries the same key and the upstream can
    recognize a re-send. A call can pass its own with ``idempotency_key=``, and a key the caller set in ``headers=``
    is kept. ``factory`` makes each key, a random UUID's text by default. It is called for each POST or PATCH that
    needs one, never where the keys are built or copied, so it may read what only a call has (a request's
    ``ContextVar``); a key it returns that is not a ``str``, is empty or blank, or is a value no header can carry fails
    that call, before anything is sent, naming ``factory=`` and what it returned.

    :raises TypeError: for a header that is not a ``str``, and a factory that cannot be called.
    :raises ValueError: for a header that is not a name (an HTTP token).
    """

    header: str = "Idempotency-Key"
    factory: Callable[[], str] = field(default=_RANDOM_UUIDS)

    def __post_init__(self) -> None:
        """Refuse a header that is not a name (an HTTP token), and a factory that cannot be called, or ``None``."""
        refuse_none("header", self.header, "a header name", "send Idempotency-Key")
        check_kind("header", self.header, str, "a header name")
        factory_wanted = "a function returning a fresh key"
        refuse_none("factory", self.factory, factory_wanted, "make each key str(uuid.uuid4())")
        check_callable("factory", self.factory, factory_wanted)
        check_header_name("header", self.header)


#: The methods :class:`IdempotencyKeys` stamps: the ones RFC 9110 does not define as idempotent.
KEYED_METHODS: Final = frozenset({"POST", "PATCH"})


class RouteOptions(TypedDict, total=False, closed=True):
    """What a :class:`Route` sets for its paths; an option left out takes the policy's.

    ``None`` turns off ``retry``, ``deadline``, ``rate`` and ``cache``; ``timeout``, which cannot be off, refuses it
    with ``TypeError``, as a call's does.

    * ``retry``: a :class:`~headgate.RetryPolicy` that replaces the policy's on these paths, or ``None`` to send once.
    * ``timeout``: :class:`Timeouts` whose set phases replace the policy's on these paths, as a view's do; a view's and
      a call's own win over it. A phase it sets may not be longer than the deadline the paths run under, and one set to
      ``math.inf`` has no limit.
    * ``deadline``: seconds a call on these paths may take in all, or ``None`` for no deadline.
    * ``rate``: a :class:`~headgate.Rate`, from which the client builds a budget of these paths' own, a
      :class:`~headgate.RateBudget` shared with whoever else holds it, or ``None`` to pace nothing of their own (the
      server's pauses still apply). Left out, the paths spend from the client's budget.
    * ``cache``: ``None`` keeps these paths out of the client's cache: neither looked up nor stored. Left out, the
      cache's own rules apply.
    """

    retry: RetryPolicy | None
    timeout: Timeouts
    deadline: float | None
    rate: Rate | RateBudget | None
    cache: None


#: The keywords :class:`RouteOptions` names, read once.
_ROUTE_KEYS: Final = frozenset(RouteOptions.__optional_keys__)

#: What ``Route(fragment)`` takes, for its refusals.
_FRAGMENT_WANTED: Final = "path segments, such as '/exports'"


def _refuse_query(fragment: str) -> None:
    """Refuse a *fragment* holding a ``?`` or a ``#``, as ``FakeTransport.reply`` refuses a path that does.

    A call's path is matched as it is sent, percent-encoded, so it holds neither: what follows one is the query or the
    fragment, which no route matches.

    :raises ValueError: naming the fragment, and what precedes the first one when that names a segment.
    """
    if (cut := next((index for index, char in enumerate(fragment) if char in "?#"), None)) is not None:
        head = fragment[:cut]
        instead = f", so write {head!r}" if head.strip("/") else ""
        msg = (
            f"Route(fragment) takes {_FRAGMENT_WANTED} (got {fragment!r}): a route matches a call's path, never its "
            f"query or fragment{instead}"
        )
        raise ValueError(msg)


@final
@sealed("build a Route of the fragment and the options its paths take")
class Route:
    """The one per-path rule: what the calls whose URL path holds ``fragment``'s segments do differently.

    ``Route(fragment, /, **options)`` takes :class:`RouteOptions`. The fragment is one or more whole path segments,
    matched anywhere in the path (``"/exports"`` matches ``/v2/exports/orders.csv``, not ``/v2/exports-archive``), as
    the cache's path filter matches. The first route whose fragment matches a call's path is that call's route,
    whole: what it sets applies, and what it leaves out comes from the policy and the client's budget. Two routes
    never combine. A call's own options, and its view's, win over its route's. A redirect's later hops keep the
    call's route.

    A route is a value: two with the same fragment and options are equal, a shared ``RateBudget`` compared by
    identity. ``copy.replace(route, fragment=..., deadline=...)`` builds a changed copy, checked as a new route is.

    :raises TypeError: for an option :class:`RouteOptions` does not name, for a value of the wrong kind, such as
        ``retry=False`` (write ``retry=None``), and for ``timeout=None``, which cannot be off: leave it out to inherit.
    :raises ValueError: for a fragment naming no segment, which would match every path, or holding a ``?`` or a
        ``#``, a query's or a fragment's, which no path holds (``%3F`` is a ``?`` inside a segment); for a deadline that
        is not positive and finite; and for a timeout longer than the route's own deadline.
    """

    __slots__ = ("_fragment", "_options")

    def __init__(self, fragment: str, /, **options: Unpack[RouteOptions]) -> None:
        """Hold *fragment* and the *options* its paths take."""
        check_kind("Route(fragment)", fragment, str, _FRAGMENT_WANTED)
        _refuse_query(fragment)
        check_fragment(fragment)
        check_options("Route", options, _ROUTE_KEYS)
        if "retry" in options:
            retry = options["retry"]
            if isinstance(retry, bool):
                msg = "retry= takes a RetryPolicy, or None to send once (got bool): write retry=None for retry=False"
                raise TypeError(msg)
            check_kind("retry", retry, (RetryPolicy, type(None)), "a RetryPolicy, or None to send once")
        if "deadline" in options:
            check_deadline(options["deadline"])
        if "timeout" in options:
            refuse_none("timeout", options["timeout"], _TIMEOUTS_WANTED, f"inherit, and {_NO_LIMIT}")
            check_timeout_fits(options["timeout"], options.get("deadline"))
        if "rate" in options:
            check_kind("rate", options["rate"], (Rate, RateBudget, type(None)), "a Rate, a RateBudget or None")
        if "cache" in options and options["cache"] is not None:
            check_kind("cache", options["cache"], (), "None, to keep these paths out of the cache")
        self._fragment = fragment
        self._options = options.copy()

    @property
    def fragment(self) -> str:
        """The path segments the route matches."""
        return self._fragment

    @property
    def options(self) -> RouteOptions:
        """A copy of what the route sets: an option it leaves out is not a key."""
        return self._options.copy()

    def __replace__(self, **changes: object) -> Route:
        """Return a route of *changes* to the fragment or the options, built anew, so each is checked; for ``copy``.

        :raises TypeError: and ``ValueError``, as the constructor raises them.
        """
        fragment = cast("str", changes.pop("fragment", self._fragment))
        return Route(fragment, **cast("RouteOptions", {**self._options, **changes}))

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, Route) and (self._fragment, self._options) == (other._fragment, other._options)

    @override
    def __hash__(self) -> int:
        return hash((self._fragment, tuple(sorted(self._options.items()))))

    @override
    def __repr__(self) -> str:
        options = "".join(f", {name}={value!r}" for name, value in self._options.items())
        return f"Route({self._fragment!r}{options})"


def match_route(routes: Sequence[Route], path: str) -> Route | None:
    """Return the first of *routes* whose fragment *path* holds, or ``None``."""
    return next((route for route in routes if path_has_fragment(path, route.fragment)), None)


@final
@sealed("set its fields, which are all the client reads")
@dataclass(frozen=True, slots=True, kw_only=True)
class CallPolicy:
    """What the stack does with every call: the pair of :class:`~headgate.CallOptions`, which override it per call.

    * ``rate``: a :class:`~headgate.Rate`, from which the client builds a budget of its own, or a
      :class:`~headgate.RateBudget` it shares with every other client given the same one. Without one (``None``) the
      client paces nothing itself, but still waits out the pauses the server asks for: a 429 or 503 with
      ``Retry-After``, and a spent ``RateLimit`` quota. Set one when the provider states its quota. A route's
      ``rate=`` overrides it on its paths.
    * ``retry``: how a call is re-sent (:class:`~headgate.RetryPolicy`), or ``None`` to send every call once. A call
      opts out with ``retry=None``, and a call's or a route's policy replaces this one.
    * ``timeout``: :class:`Timeouts`; a phase it leaves unset takes its default (:attr:`Timeouts.DEFAULT`). A phase it
      sets may not be longer than ``deadline``, since it could never take effect.
    * ``deadline``: seconds the whole logical call may take, every attempt, wait and the body read included; ``None``
      for none. Past it the call raises ``ClientTimeoutError``. A call overrides it with ``deadline=``.
    * ``breaker``: the circuit breaker: a :class:`~headgate.BreakerPolicy`, from which the client builds breakers of
      its own, a :class:`~headgate.breaker.BreakerRegistry` whose breakers it shares with whoever else holds it, or
      ``None`` for none.
    * ``cache``: an opt-in :class:`~headgate.HttpCache`.
    * ``idempotency``: stamp idempotency keys on POST and PATCH (:class:`IdempotencyKeys`), or ``None``.
    * ``routes``: the per-path rules (:class:`Route`), in order, held as a ``tuple``: a call's first matching route
      sets its retry, timeout, deadline, rate and cache, and what it leaves out comes from here. A route after one that
      matches every path it does, one of the same paths included, could never apply, and raises ``ValueError``: put
      ``Route("/a/b")`` before ``Route("/a")``.
    """

    rate: Rate | RateBudget | None = None
    retry: RetryPolicy | None = field(default_factory=RetryPolicy)
    timeout: Timeouts = field(default_factory=Timeouts)
    deadline: float | None = 60.0
    breaker: BreakerPolicy | BreakerRegistry | None = field(default_factory=BreakerPolicy)
    cache: HttpCache | None = None
    idempotency: IdempotencyKeys | None = None
    routes: Sequence[Route] = ()

    def __post_init__(self) -> None:
        """Refuse an option of the wrong kind, a bad deadline, and a timeout longer than its deadline; freeze the rules.

        A deadline must be positive and finite, and a timeout (the policy's or a route's) no longer than the deadline
        it runs under.

        :raises TypeError: for a ``rate`` that is neither a ``Rate``, a ``RateBudget`` nor ``None``, such as a bare
            number, a ``retry`` that is neither a :class:`~headgate.RetryPolicy` nor ``None`` (a ``bool``
            included), or a ``breaker`` that is neither a :class:`~headgate.BreakerPolicy`, a ``BreakerRegistry`` nor
            ``None``; and for ``timeout=None``, which cannot be off: leave it out for :attr:`Timeouts.DEFAULT`.
        """
        check_kind(
            "rate",
            self.rate,
            (Rate, RateBudget, type(None)),
            "a Rate, such as Rate.per_second(10), a RateBudget or None",
        )
        check_kind("retry", self.retry, (RetryPolicy, type(None)), "a RetryPolicy, or None to send every call once")
        check_kind(
            "breaker",
            self.breaker,
            (BreakerPolicy, BreakerRegistry, type(None)),
            "a BreakerPolicy, a shared BreakerRegistry, or None for no breaker",
        )
        check_kind("cache", self.cache, (HttpCache, type(None)), "an HttpCache, or None for no cache")
        check_kind("idempotency", self.idempotency, (IdempotencyKeys, type(None)), "IdempotencyKeys(), or None")
        check_deadline(self.deadline)
        refuse_none("timeout", self.timeout, _TIMEOUTS_WANTED, f"take Timeouts.DEFAULT, and {_NO_LIMIT}")
        check_timeout_fits(self.timeout, self.deadline)
        wanted = "a sequence of Route, in order, such as (Route('/exports', deadline=300.0),)"
        refuse_none("routes", self.routes, wanted, "set no route")
        if isinstance(self.routes, Route):
            check_kind("routes", self.routes, (), wanted)
        check_collection("routes", self.routes, wanted)
        routes = tuple(self.routes)
        for route in routes:
            check_kind("routes", route, Route, wanted)
            options = route.options
            if "timeout" in options and "deadline" not in options:
                check_timeout_fits(options["timeout"], self.deadline)
        _refuse_shadowed(routes)
        object.__setattr__(self, "routes", routes)


def _refuse_shadowed(routes: tuple[Route, ...]) -> None:
    """Refuse a route that an earlier one shadows: one whose fragment's segments it holds matches every path it does.

    A call takes the first route its path holds, so such a route never applies: a repeat, or ``Route("/a/b")`` after
    ``Route("/a")``.

    :raises ValueError: naming both routes by their place and fragment, and what to write instead.
    """
    for later, route in enumerate(routes):
        segments = path_segments(route.fragment)
        for earlier, before in enumerate(routes[:later]):
            if segments_hold(segments, before.fragment):
                same = path_segments(before.fragment) == segments
                why = "matches the same paths" if same else "matches every path it does"
                instead = (
                    "give each path one Route, with all its options" if same else f"put Route({route.fragment!r}) first"
                )
                msg = (
                    f"routes[{later}], Route({route.fragment!r}), never applies: routes[{earlier}], "
                    f"Route({before.fragment!r}), {why}, and a call takes the first route that matches its path; "
                    f"{instead}"
                )
                raise ValueError(msg)


def _is_bare_origin(url: httpx2.URL) -> bool:
    """Return whether *url* is an http(s) origin and nothing more: a host, no path, query, fragment or userinfo."""
    return (
        url.scheme in _ORIGIN_SCHEMES
        and bool(url.host)
        and url.path == "/"
        and not (url.query or url.fragment or url.userinfo)
    )


#: The API root ``Client(base_url=)``'s refusals show as an example.
_BASE_URL_EXAMPLE: Final = "'https://api.example.com/v1'"

#: What follows a URL's first ``?`` or ``#``: a query or fragment, any of whose names and values may be a secret.
_AFTER_QUERY: Final = re.compile(r"(?<=[?#]).+", re.DOTALL)


def check_base_url(base_url: str) -> None:
    """Refuse a *base_url* a call's path cannot be joined onto: an http(s) URL with a host, and nothing after its path.

    httpx2 appends a call's path to whatever *base_url* ends with, a query or a fragment included, and sends a userinfo
    as an ``Authorization`` header, which no auth declares. Each refusal shows the URL redacted, and cut after its first
    ``?`` or ``#``.

    :raises ValueError: naming ``base_url=`` and what to write instead.
    """
    # Redacted as text, which keeps an empty "?" or "#" that splitting the URL would drop, and a "#" in a userinfo,
    # then cut: a secret may sit under any query name, not only those redaction knows.
    shown = repr(shorten(_AFTER_QUERY.sub("…", hide_userinfo(base_url), count=1)))
    absolute = f"base_url= takes an absolute http(s) URL, such as {_BASE_URL_EXAMPLE} (got {shown})"
    try:
        url = httpx2.URL(base_url)
    except httpx2.InvalidURL:
        # httpx2's reason quotes the part it could not read, which may be a password: say only that it is no URL.
        msg = f"{absolute}: it is not a URL httpx2 can read"
        raise ValueError(msg) from None
    if not (url.scheme and url.host):
        msg = f"{absolute}: start it with https:// and the host"
    elif url.scheme not in _ORIGIN_SCHEMES:
        msg = f"base_url= takes an http or https URL, such as {_BASE_URL_EXAMPLE} (got {shown}): headgate speaks HTTP"
    # The text, not the parsed parts: the path is appended after an empty "?" or "#" too.
    elif "?" in base_url or "#" in base_url:
        msg = (
            f"base_url= takes a URL with no query or fragment (got {shown}): every call's path would be appended to "
            "it, a key there included; send a key with QueryParamAuth, other parameters with params="
        )
    elif url.userinfo:
        msg = (
            f"base_url= takes a URL with no user or password (got {shown}): httpx2 would send them as an "
            "Authorization header no auth declares; use an Auth, such as StaticHeaderAuth({'Authorization': ...})"
        )
    else:
        return
    raise ValueError(msg)


#: Whatever follows a URL's scheme, host and port and the ``/``, ``?`` or ``#`` after them (group 1, kept): an origin
#: has none, and a path may hold a token (``/bot<token>/``), which a refusal does not show. A ``//`` is the authority's
#: at the start or after a ``:`` (``https://``, `` https://`` with a space, ``"https://`` with a quote), and the scheme
#: and it are matched atomically, so a URL with nothing after its host is left whole, never cut inside its ``//``.
_PAST_HOST: Final = re.compile(r"^((?>(?:[^/?#]*:)?(?://)?)[^/?#]*[/?#]).+", re.DOTALL)


def _normalized_origin(text: str, *, what: str = "trusted origin") -> str:
    """Return *text*, an ``http(s)://host[:port]`` origin, normalized; ``ValueError`` naming *what* for any other."""
    try:
        url = httpx2.URL(text)
    except httpx2.InvalidURL:
        url = None
    if url is None or not _is_bare_origin(url):
        shown = repr(shorten(_PAST_HOST.sub(r"\g<1>…", hide_userinfo(str(text)), count=1)))
        msg = f"{what} must be an http(s) origin such as 'https://host[:port]' (got {shown})"
        raise ValueError(msg)
    return origin_text(origin_of(url))


def declared_origins(owner: str, declared: object) -> frozenset[str]:
    """Return *declared*, an auth's ``own_request_origins``, each checked and normalized as a trusted origin is.

    :raises TypeError: for anything but a ``frozenset`` of ``str``, naming *owner*'s attribute.
    :raises ValueError: for an entry that is no ``http(s)://host[:port]`` origin, naming the attribute.
    """
    attribute = f"{owner}.own_request_origins"
    if not isinstance(declared, frozenset):
        got = named(declared)
    elif strays := sorted({named(origin) for origin in declared if not isinstance(origin, str)}):
        got = f"a frozenset holding {', '.join(strays)}"
    else:
        return frozenset(_normalized_origin(origin, what=f"an entry of {attribute}") for origin in declared)
    msg = (
        f"{attribute} must be a frozenset of origins as text, such as frozenset({{'https://auth.example'}}) (got {got})"
    )
    raise TypeError(msg)


#: What a proxy URL's error calls a URL httpx2 cannot parse, or one with no scheme, or a scheme without its ``//``.
_MALFORMED = "malformed"


def _check_proxy(proxy: str) -> None:
    """Raise ``ValueError`` for a proxy URL httpx2 cannot use: another scheme, or no host to connect to."""
    try:
        url = httpx2.URL(proxy)
    except httpx2.InvalidURL:
        url = None
    scheme = _MALFORMED
    # A scheme counts with its "//": in "token:x@host" httpx2 reads the user, a secret, as one, which no message shows.
    if url is not None and url.scheme and proxy[len(url.scheme) :].startswith("://"):
        scheme = url.scheme
    if scheme not in _PROXY_SCHEMES:
        msg = f"proxy must be an http, https or socks5 URL (got a {scheme} URL)"
        raise ValueError(msg)
    if url is not None and not url.host:
        msg = "proxy must name the host to connect to, such as 'http://proxy.example:3128' (got a URL with no host)"
        raise ValueError(msg)


def check_hooks(name: str, values: Iterable[object]) -> None:
    """Refuse an upstream-httpx object among *values*, a client's ``observers`` or ``middleware``."""
    for value in values:
        reject_upstream_httpx(value, what=f"an entry of {name}")


def _refuse_class(option: str, item: object, wanted: str) -> None:
    """Refuse a hook given as its class, whose methods would be called unbound, saying to build one.

    :raises TypeError: naming *option*, what it takes (*wanted*) and the class.
    """
    if isinstance(item, type):
        msg = f"{option}= takes {wanted} (got the class {item.__name__}): write {item.__name__}()"
        raise TypeError(msg)


def check_middleware(middleware: Iterable[object]) -> None:
    """Refuse a middleware that does not declare the credentials it stamps as two frozensets, or splits a name.

    A middleware whose call is not a coroutine function is refused too: its response is awaited, so a sync one failed
    only at the first call.
    """
    for item in middleware:
        _refuse_class("middleware", item, "middleware instances")
        name = callable_name(item)
        for attribute in ("credential_headers", "credential_params"):
            names = getattr(item, attribute, None)
            if not (isinstance(names, frozenset) and all(isinstance(n, str) for n in names)):
                msg = (
                    f"middleware {name} must declare credential_headers and credential_params as frozensets of "
                    "names, empty when it stamps none"
                )
                raise TypeError(msg)
            check_not_letters(f"{name}.{attribute}", names)
            if attribute == "credential_headers":
                refuse_undeclarable(f"{name}.{attribute}", names)
        # A function or partial is asked itself; an object, through its bound __call__.
        if not (inspect.iscoroutinefunction(item) or (callable(item) and inspect.iscoroutinefunction(item.__call__))):
            msg = (
                f"middleware {name} must be an async callable, async def __call__(self, request, call_next), since "
                "the client awaits the response it returns"
            )
            raise TypeError(msg)


def check_observers(observers: Iterable[object]) -> None:
    """Refuse an observer with no callable ``notify``, or whose ``notify`` is async (see :func:`is_async`).

    Without one, every event would fail into ``observer_failures()``; an async one's events would be dropped, since the
    client calls ``notify`` and never awaits it. A plain ``notify`` returning a coroutine is told only by calling it:
    the emitter counts each such event as a failure.
    """
    for item in observers:
        _refuse_class("observers", item, "Observer instances")
        notify: object = getattr(item, "notify", None)
        if not callable(notify):
            name = callable_name(item)
            msg = f"observers= takes Observers, each with a notify(event) method (got {name}, which has none)"
            raise TypeError(msg)
        # Not unwrapped: a plain decorator's wrapper of an async notify may hand its coroutine to a task.
        if is_async(notify, unwrap=False):
            msg = (
                f"observer {type(item).__qualname__}'s notify is async, so its events would be dropped unawaited: "
                "write def notify(self, event), and hand slow work to a queue or a task"
            )
            raise TypeError(msg)


@final
@sealed("set its fields, which are all the client reads")
@dataclass(frozen=True, slots=True, kw_only=True)
class SecurityOptions:
    """Where a client's requests and credentials may go, passed as ``HttpOptions(security=...)``.

    * ``trusted_origins``: origins besides ``base_url``'s that credentials may be sent to (``"https://host[:port]"``),
      held as a ``frozenset``; every other origin gets the request without them (see :mod:`headgate.security`).
    * ``block_private_hosts``: ``True`` turns on the SSRF guard: a request to a host that is, or resolves to, an
      address that is not globally routable raises :class:`~headgate.errors.ForbiddenDestinationError`, on every hop,
      and the default transport and ``headgate.curl.AsyncCurlTransport`` connect only to the addresses they checked. It
      cannot be combined with ``HttpOptions.proxy``, since a proxy resolves the target itself; over any other custom
      ``HttpOptions.transport`` every hop is checked but not pinned.
    * ``resolver``: how the SSRF guard resolves names (:data:`~headgate.security.Resolver`), the event loop's
      ``getaddrinfo`` by default; only with ``block_private_hosts=True``. It is an async function, or an object whose
      ``__call__`` is one, in a ``functools.partial`` or behind a plain decorator too, and ``TypeError`` refuses any
      other here, one behind ``functools.cache`` included, which hands a second lookup the coroutine the first awaited;
      an answer that is not IP addresses as text (``getaddrinfo``'s own entries) raises ``TypeError`` at the lookup. A
      name it cannot resolve raises ``OSError`` (``socket.gaierror``), a network failure; anything else it raises fails
      the call as it is.
    * ``check``: which addresses the SSRF guard refuses (:data:`~headgate.security.AddressCheck`), returning why it
      refuses one or ``None``; :func:`~headgate.security.forbidden_reason` by default, which a check of your own can
      defer to for every address it does not decide itself. A check of your own only with ``block_private_hosts=True``;
      an async one raises ``TypeError`` here, since the guard calls it without awaiting. Any other answer (a ``bool``,
      an empty or blank reason, a coroutine, which is closed unrun) raises ``TypeError`` at the first address it
      judges, and what it raises fails the call as it is.
    """

    trusted_origins: Collection[str] = frozenset()
    block_private_hosts: bool = False
    resolver: Resolver | None = None
    check: AddressCheck = forbidden_reason

    def __post_init__(self) -> None:
        """Refuse a value of the wrong kind, and a resolver or check without the SSRF guard; normalize the origins.

        ``resolver=None`` is the event loop's resolver; ``None`` for any other option says to leave it out.
        """
        origins_wanted = "a collection of origins, such as ('https://cdn.example',)"
        refuse_none("trusted_origins", self.trusted_origins, origins_wanted, "trust no origin but base_url's")
        check_names("trusted_origins", self.trusted_origins, origins_wanted, kind=(str, httpx2.URL))
        refuse_none("block_private_hosts", self.block_private_hosts, "a bool", "run no SSRF guard")
        check_kind("block_private_hosts", self.block_private_hosts, bool, "a bool")
        if self.resolver is not None:
            check_callable("resolver", self.resolver, "a resolver function, or None")
            check_async(
                "resolver",
                self.resolver,
                "an async function of a host and a port, such as async def resolve(host, port)",
                harm="the guard awaits the addresses it returns",
            )
        if self.check is None:
            msg = "check= takes an address check, not None: leave it out for forbidden_reason, the default"
            raise TypeError(msg)
        check_wanted = "an address check, such as headgate.security.forbidden_reason"
        check_callable("check", self.check, check_wanted)
        # Not unwrapped: a plain wrapper of an async check may run it another way; its coroutine fails at the lookup.
        if is_async(self.check, unwrap=False):
            msg = (
                f"check= takes {check_wanted} (got {callable_name(self.check)}, which is async): the guard calls it "
                "without awaiting, so write def check(address)"
            )
            raise TypeError(msg)
        given = {"resolver": self.resolver is not None, "check": self.check is not forbidden_reason}
        for option, set_ in given.items():
            if set_ and not self.block_private_hosts:
                msg = f"{option}= is used only by the SSRF guard, so it needs block_private_hosts=True"
                raise ValueError(msg)
        object.__setattr__(self, "trusted_origins", frozenset(map(_normalized_origin, self.trusted_origins)))


@final
class _Headers(Mapping[str, str]):
    """The headers an :class:`HttpOptions` holds: a read-only mapping that copies, deep-copies and pickles with it.

    A ``mappingproxy`` is read-only too, but neither deep-copies nor pickles, and a ``dict`` would take an edit and drop
    it unsaid, since the options hold a copy of what they were given. Its ``repr`` is the ``dict``'s.
    """

    __slots__ = ("_headers",)

    def __init__(self, headers: Mapping[str, str]) -> None:
        """Hold a copy of *headers*."""
        self._headers = dict(headers)

    @override
    def __getitem__(self, name: str) -> str:
        return self._headers[name]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._headers)

    @override
    def __len__(self) -> int:
        return len(self._headers)

    @override
    def __repr__(self) -> str:
        return repr(self._headers)

    def copy(self) -> dict[str, str]:
        """Return the headers as a new ``dict``, as a ``mappingproxy``'s ``copy()`` did."""
        return dict(self._headers)

    def __or__(self, other: Mapping[str, str]) -> dict[str, str]:
        """Return these headers merged with *other*'s as a new ``dict``, *other*'s winning a clash, as ``dict`` does."""
        return {**self._headers, **other}

    def __ror__(self, other: Mapping[str, str]) -> dict[str, str]:
        """Return *other*'s headers merged with these as a new ``dict``, these winning a clash, as ``dict`` does."""
        return {**other, **self._headers}


@final
@sealed("set its fields, which are all the client reads")
@dataclass(frozen=True, slots=True, kw_only=True)
class HttpOptions:
    """How a request is sent and its response read.

    * ``transport``: a custom network transport (``headgate.curl.AsyncCurlTransport``, a test double), which then owns
      its own TLS, pool and proxy: ``ssl_context``, ``limits`` and ``proxy`` configure only the default transport, an
      HTTP/2 ``httpx2.AsyncHTTPTransport``. The client closes the transport when it closes; a curl transport that
      several clients share is closed with the last of them, and ``Client()`` raises ``ValueError`` on a closed one.
      Its ``handle_async_request`` returns what the client awaits: an ``async def``'s coroutine, or the one a plain
      ``def`` hands back from another transport (``super()``'s, say). It answers with a response whose stream is an
      ``httpx2.AsyncByteStream`` (one built with ``content=`` or ``json=`` is); a call that returns a response itself,
      or one over a sync stream, raises ``TypeError`` naming the transport. It raises httpx2's exceptions
      (``httpx2.ConnectError``, ``httpx2.ReadTimeout``) or an ``OSError`` for a network failure, which the retry policy
      judges and the client raises as ``TransportError``: anything else, another library's error, fails the call as it
      is.
    * ``headers``: sent on every request to ``base_url``'s origin and the ``trusted_origins``; any other origin gets
      only ``User-Agent``, ``Content-Type``, the ``Accept`` headers and the ones that frame the request among them. A
      call's ``headers=`` wins a clash.
      They are merged by name, so each is named once: one named twice, in any case, raises ``ValueError``, as does a
      name that is not an HTTP token and a value holding CR, LF or NUL, which no request can carry. ``Client()``
      raises ``ValueError`` for one its auth sets itself, since the auth would take it as the caller's credential.
      They are copied into a read-only mapping of the options' own, so an edit to what was given changes nothing the
      client sends and one to the mapping raises ``TypeError``; it copies, deep-copies and pickles with the options.
    * ``follow_redirects`` and ``max_redirects``: the client's default, which a call can override, and the hop limit.
      httpx2 counts an auth flow's hops in the same history as redirects, so each request a
      :class:`~headgate.CachedTokenAuth` mint sends, and a 401 it re-mints after, uses one of ``max_redirects`` too.
    * ``max_response_bytes``: the cap on a buffered body, counted after decompression.
    * ``response_check``: a response check run on every final response (see :data:`~headgate.ResponseCheck`). It sees
      only the final response, so a refusal written on a followed hop would be skipped, and it therefore requires
      ``follow_redirects=False``. The client calls it without awaiting, so an ``async def`` one, a
      ``functools.partial`` of one, or an object whose ``__call__`` is one raises ``TypeError`` here.
    * ``security``: where requests and credentials may go (:class:`SecurityOptions`): trusted origins and the SSRF
      guard.
    * ``user_agent``: a product token sent before headgate's own (``"<user_agent> headgate/<v> httpx2/<v>
      python/<v>"``); without one, headgate's alone. A ``User-Agent`` in ``headers`` replaces the whole header, so the
      two together raise ``ValueError``.
    * ``cookies``: ``True`` keeps httpx2's cookie jar; by default no cookie a response sets is stored or sent back.
      ``Client()`` raises ``ValueError`` for an auth that stamps a cookie beside the jar, which sets one first, unless
      its own ``skips`` tells them apart.
    * ``request_id_headers``: the response headers a ``ClientError``'s ``request_id`` is read from, in order, first
      match wins; held as a ``tuple``, lower-cased.

    The timeouts are the policy's (``CallPolicy(timeout=)``), and the observers and middleware the client's own
    (``Client(observers=, middleware=)``): parts of the stack, not settings of how a request is sent.

    Nothing is read from the environment: no proxy variable, no ``.netrc``, no ``SSL_CERT_FILE``.
    """

    transport: httpx2.AsyncBaseTransport | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    follow_redirects: bool = True
    max_redirects: int = 5
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    response_check: ResponseCheck | None = None
    security: SecurityOptions = field(default_factory=SecurityOptions)
    ssl_context: ssl.SSLContext | None = None
    limits: httpx2.Limits = field(default_factory=lambda: DEFAULT_LIMITS)
    proxy: str | None = None
    user_agent: str | None = None
    cookies: bool = False
    request_id_headers: Sequence[str] = DEFAULT_REQUEST_ID_HEADERS

    def __post_init__(self) -> None:
        """Validate every option, and freeze and normalize the collections."""
        self._check_kinds()
        self._check_transport()
        _check_positive("max_response_bytes", self.max_response_bytes)
        if self.max_redirects < 0:
            msg = f"max_redirects must be >= 0 (got {self.max_redirects})"
            raise ValueError(msg)
        self._check_guard()
        if self.response_check is not None and self.follow_redirects:
            msg = "an HttpOptions with a response_check= must set follow_redirects=False"
            raise ValueError(msg)
        if self.user_agent is not None and (not self.user_agent or not self.user_agent.isprintable()):
            msg = "user_agent must be a non-empty, printable product token"
            raise ValueError(msg)
        if self.user_agent is not None:
            check_header_value("user_agent", self.user_agent, "User-Agent")
        if self.user_agent is not None and "user-agent" in {name.lower() for name in self.headers}:
            msg = (
                "user_agent= and headers= both set User-Agent: give user_agent= for a product token sent before "
                "headgate's own, or the header for the whole of it, not both"
            )
            raise ValueError(msg)
        names = tuple(name.lower() for name in self.request_id_headers)
        if not all(names):
            msg = "request_id_headers must name headers"
            raise ValueError(msg)
        object.__setattr__(self, "headers", _Headers(self.headers))
        object.__setattr__(self, "request_id_headers", names)

    @override
    def __repr__(self) -> str:
        """Return the options as a dataclass shows them, but each header's value as ``'***'``: it may be a key."""
        shown = {item.name: getattr(self, item.name) for item in fields(self)}
        shown["headers"] = dict.fromkeys(self.headers, "***")
        shown["proxy"] = None if self.proxy is None else hide_userinfo(self.proxy)
        return f"HttpOptions({', '.join(f'{name}={value!r}' for name, value in shown.items())})"

    def _check_kinds(self) -> None:
        """Refuse a value of the wrong kind where it is written, rather than at the first request.

        ``None`` is refused, in a call option's words, for every option that cannot be off, saying what leaving it out
        does. ``transport=``, ``ssl_context=``, ``proxy=`` and ``user_agent=`` take ``None`` as their default (the
        HTTP/2 transport, verified TLS, no proxy, headgate's product token alone), and ``response_check=None`` checks
        nothing.
        """
        if self.transport is not None and not isinstance(self.transport, httpx2.AsyncBaseTransport):
            reject_upstream_httpx(self.transport, what="transport")
            check_kind("transport", self.transport, (), "an httpx2.AsyncBaseTransport, or None")
        refuse_none("headers", self.headers, HEADERS_WANTED, "add none")
        check_default_headers("headers", self.headers)
        refuse_none("follow_redirects", self.follow_redirects, "a bool", "follow redirects")
        check_kind("follow_redirects", self.follow_redirects, bool, "a bool")
        refuse_none("max_redirects", self.max_redirects, "a number of hops, an int", "follow 5 at most")
        check_int("max_redirects", self.max_redirects, "a number of hops, an int")
        bytes_wanted = "a number of bytes, an int"
        # 32 MiB is DEFAULT_MAX_RESPONSE_BYTES.
        refuse_none("max_response_bytes", self.max_response_bytes, bytes_wanted, "cap a body at 32 MiB")
        check_int("max_response_bytes", self.max_response_bytes, bytes_wanted)
        if self.response_check is not None:
            check_callable("response_check", self.response_check, "a function of the response, or None")
            # Not unwrapped, as a SecurityOptions check is not: a plain wrapper's coroutine is refused at the call.
            if is_async(self.response_check, unwrap=False):
                msg = (
                    "response_check= takes a function of the response, or None (got "
                    f"{callable_name(self.response_check)}, which is async): the client calls it without awaiting, so "
                    "write def check(response)"
                )
                raise TypeError(msg)
        refuse_none(
            "security", self.security, "SecurityOptions(...)", "trust no origin but base_url's, with no SSRF guard"
        )
        check_kind("security", self.security, SecurityOptions, "SecurityOptions(...)")
        check_kind("ssl_context", self.ssl_context, (ssl.SSLContext, type(None)), "an ssl.SSLContext, or None")
        refuse_none("limits", self.limits, "httpx2.Limits(...)", "open 10 connections at most, keeping 5 alive")
        check_kind("limits", self.limits, httpx2.Limits, "httpx2.Limits(...)")
        check_kind("proxy", self.proxy, (str, type(None)), "a proxy URL, or None")
        check_kind("user_agent", self.user_agent, (str, type(None)), "a product token, or None")
        refuse_none("cookies", self.cookies, "a bool", "keep no cookie")
        check_kind("cookies", self.cookies, bool, "a bool")
        ids_wanted = "a sequence of header names, in order, such as ('x-trace-id',)"
        # The defaults are DEFAULT_REQUEST_ID_HEADERS.
        ids_left_out = "read x-request-id, request-id, x-amzn-requestid, x-ms-request-id and cf-ray"
        refuse_none("request_id_headers", self.request_id_headers, ids_wanted, ids_left_out)
        check_names("request_id_headers", self.request_id_headers, ids_wanted)

    def _check_guard(self) -> None:
        """Refuse the SSRF guard with a proxy, which would resolve the target past it."""
        if self.security.block_private_hosts and self.proxy is not None:
            msg = "block_private_hosts=True cannot be combined with proxy=: the proxy resolves the target itself"
            raise ValueError(msg)

    def _check_transport(self) -> None:
        """Refuse an upstream-httpx transport, and default-transport settings next to a custom transport.

        Its send is not judged here: a plain ``def`` may return the coroutine of another transport's, which only its
        call shows (see ``SendTrackingTransport``).
        """
        if self.transport is None:
            if self.proxy is not None:
                _check_proxy(self.proxy)
            return
        reject_upstream_httpx(self.transport, what="transport")
        configured = [
            name
            for name, is_set in (
                ("ssl_context", self.ssl_context is not None),
                ("limits", self.limits != DEFAULT_LIMITS),
                ("proxy", self.proxy is not None),
            )
            if is_set
        ]
        if configured:
            msg = f"{', '.join(configured)} configure the default transport, so they cannot be combined with transport="
            raise ValueError(msg)
