# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The option objects: what each validates, and what each makes the client do on the wire.

Construction arguments headgate hands to httpx2 (``trust_env``, the TLS context, the pool, the proxy, the redirect
limit) are observed by recording what the default transport and the ``httpx2.AsyncClient`` are built with; everything
else is observed on the requests a scripted network receives.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import dataclasses
import importlib.metadata
import math
import pickle
import re
import ssl
import sys
import time
import uuid
from collections.abc import MutableMapping
from dataclasses import replace
from textwrap import dedent
from types import MethodType
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast, override

import httpx2
import pytest

from headgate import (
    CallPolicy,
    Client,
    HttpOptions,
    IdempotencyKeys,
    Next,
    Rate,
    RetryPolicy,
    Route,
    SecurityOptions,
    Timeouts,
    TransportError,
    UpstreamStatusError,
    nothing,
)
from headgate._options import DEFAULT_LIMITS
from headgate._user_agent import DEFAULT_USER_AGENT, headgate_version
from headgate.testing import budget_for
from tests.support.wire import Script

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator, Mapping
    from pathlib import Path
    from types import CoroutineType, MappingProxyType


_RATE = Rate.per_second(1000)
_BASE = "https://api.example.test"

type Rows = list[int]
_KEY = "key-1"


def _client(script: Script, *, policy: CallPolicy | None = None, http: HttpOptions | None = None) -> Client:
    """Build a client over *script* with *policy* and *http*, whose transport is replaced by the script's."""
    options = replace(http or HttpOptions(), transport=script.transport())
    return Client(base_url=_BASE, policy=dataclasses.replace(policy or CallPolicy(), rate=_RATE), http=options)


# --- Upstream httpx objects are refused by name ---


class _UpstreamTransport(httpx2.AsyncBaseTransport):
    """Stands in for an upstream ``httpx`` transport: a class whose module is ``httpx``'s."""


_UpstreamTransport.__module__ = "httpx._transports.default"


class _UpstreamAuth(httpx2.Auth):
    """Stands in for an upstream ``httpx`` auth."""


_UpstreamAuth.__module__ = "httpx._auth"


class _UpstreamObserver:
    """Stands in for an observer an upstream ``httpx`` integration supplies."""

    def notify(self, event: object) -> None:
        """Ignore *event*."""


_UpstreamObserver.__module__ = "httpx"


class _UpstreamHook:
    """Stands in for an upstream ``httpx`` event hook passed as middleware, declaring what a middleware must."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Callable[[httpx2.Request], object]) -> httpx2.Response:
        """Never run: the options refuse it first."""
        del request, call_next
        raise AssertionError


_UpstreamHook.__module__ = "httpx._client"


@pytest.mark.parametrize(
    ("build", "what"),
    [
        pytest.param(lambda: HttpOptions(transport=_UpstreamTransport()), "transport", id="transport"),
        pytest.param(
            lambda: Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), observers=(_UpstreamObserver(),)),
            "observers",
            id="observer",
        ),
        pytest.param(
            lambda: Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), middleware=(_UpstreamHook(),)),
            "middleware",
            id="event-hook",
        ),
        pytest.param(
            lambda: Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), auth=cast("Any", _UpstreamAuth())),
            "auth",
            id="auth",
        ),
    ],
)
def test_an_upstream_httpx_object_is_refused_by_name(build: Callable[[], object], what: str) -> None:
    """Refuse an object from upstream ``httpx`` where it is passed, saying so, rather than failing later."""
    with pytest.raises(TypeError, match=f"{what}.*upstream httpx"):
        build()


# --- HttpOptions validation ---


def _ok(request: httpx2.Request) -> httpx2.Response:
    """Answer 200."""
    return httpx2.Response(200, request=request)


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: HttpOptions(proxy="ftp://proxy.example.test"),
            "proxy must be an http, https or socks5 URL (got a ftp URL)",
        ),
        (lambda: HttpOptions(proxy="http://[::1"), "proxy must be an http, https or socks5 URL (got a malformed URL)"),
        (
            lambda: HttpOptions(proxy="//p.test:8080"),
            "proxy must be an http, https or socks5 URL (got a malformed URL)",
        ),
        (
            lambda: HttpOptions(proxy="http:user:s3cret@proxy.example.test:8080"),
            "proxy must be an http, https or socks5 URL (got a malformed URL)",
        ),
        (
            lambda: HttpOptions(proxy="s3cret-token:x@proxy.example.test:8080"),
            "proxy must be an http, https or socks5 URL (got a malformed URL)",
        ),
        (
            lambda: HttpOptions(proxy="socks5://:1080"),
            "proxy must name the host to connect to, such as 'http://proxy.example:3128' (got a URL with no host)",
        ),
        (lambda: Route("/"), "fragment must name at least one path segment (got '/')"),
        (lambda: Route("/x", deadline=0.0), "deadline must be > 0 and finite, or None (got 0.0)"),
        (
            lambda: IdempotencyKeys(header=""),
            "header= takes header names that are HTTP tokens, of letters, digits and !#$%&'*+-.^_`|~ (got '')",
        ),
    ],
    ids=[
        "other-scheme",
        "unparsable",
        "no-scheme",
        "no-slashes",
        "token-as-user",
        "no-host",
        "empty-route",
        "route-deadline",
        "empty-header",
    ],
)
def test_a_bad_option_says_exactly_what_is_wrong(build: Callable[[], object], message: str) -> None:
    """Refuse a bad option with a message naming the option and what it got."""
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        build()


@pytest.mark.parametrize(
    ("build", "match"),
    [
        (lambda: Timeouts(read=0.0), "read"),
        (lambda: Timeouts(write=float("nan")), "write"),
        (lambda: Timeouts(connect=0.0), "connect"),
        (lambda: Timeouts(pool=-1.0), "pool"),
        (lambda: HttpOptions(max_redirects=-1), "max_redirects"),
        (lambda: HttpOptions(user_agent=""), "user_agent"),
        (lambda: HttpOptions(user_agent="app/1\r\nX-Injected: 1"), "user_agent"),
        (lambda: HttpOptions(request_id_headers=("x-request-id", "")), "request_id_headers"),
        (lambda: HttpOptions(proxy="ftp://proxy.example.test"), "proxy"),
        (lambda: HttpOptions(proxy="http://[::1"), "proxy"),
        (lambda: SecurityOptions(trusted_origins=frozenset({"https://cdn.example.test/files"})), "trusted origin"),
        (lambda: SecurityOptions(trusted_origins=frozenset({"https://cdn.example.test?x=1"})), "trusted origin"),
        (lambda: SecurityOptions(trusted_origins=frozenset({"ftp://cdn.example.test"})), "trusted origin"),
        (lambda: SecurityOptions(trusted_origins=frozenset({"https://user@cdn.example.test"})), "trusted origin"),
        (lambda: SecurityOptions(trusted_origins=frozenset({"https://[::1"})), "trusted origin"),
        (lambda: SecurityOptions(trusted_origins=frozenset({"/relative"})), "trusted origin"),
        (lambda: CallPolicy(deadline=0.0), "deadline"),
        (lambda: CallPolicy(deadline=float("inf")), "deadline"),
        (lambda: Route(""), "fragment"),
        (lambda: Route("/x", deadline=0.0), "deadline"),
        (lambda: IdempotencyKeys(header=""), "header"),
    ],
)
def test_an_option_refuses_a_nonsense_value(build: Callable[[], object], match: str) -> None:
    """Fail where the option is written, not at the first request."""
    with pytest.raises(ValueError, match=match):
        build()


@pytest.mark.parametrize(
    ("build", "named"),
    [
        (lambda: HttpOptions(transport=httpx2.MockTransport(_ok), ssl_context=ssl.create_default_context()), "ssl"),
        (lambda: HttpOptions(transport=httpx2.MockTransport(_ok), limits=httpx2.Limits(max_connections=1)), "lim"),
        (lambda: HttpOptions(transport=httpx2.MockTransport(_ok), proxy="http://proxy.example.test"), "proxy"),
    ],
)
def test_default_transport_settings_cannot_ride_a_custom_transport(build: Callable[[], object], named: str) -> None:
    """Refuse TLS, pool and proxy settings next to a custom transport, which owns its own."""
    with pytest.raises(ValueError, match=named):
        build()


def test_options_freeze_and_normalize_what_they_are_given() -> None:
    """Copy headers into a read-only mapping, normalize origins and request-id names, and make sequences tuples.

    An edit to the headers read raises ``TypeError``: a read that was a new ``dict`` took one, and dropped it unsaid.
    """
    headers = {"X-A": "1"}
    routes = [Route("/r", rate=_RATE), Route("/reports")]
    origins = frozenset({"HTTPS://CDN.example.test:443/", "http://files.example.test:8080"})
    options = HttpOptions(
        headers=headers, request_id_headers=("X-Trace-Id",), security=SecurityOptions(trusted_origins=origins)
    )
    policy = CallPolicy(routes=tuple(routes))
    headers["X-A"] = "changed"

    with pytest.raises(TypeError, match="does not support item assignment"):
        cast("dict[str, str]", options.headers)["X-A"] = "edited"
    assert not isinstance(options.headers, MutableMapping)
    assert (options.headers, len(options.headers), options.headers["X-A"]) == ({"X-A": "1"}, 1, "1")
    assert options.headers is options.headers
    assert options.security.trusted_origins == {"https://cdn.example.test", "http://files.example.test:8080"}
    assert options.request_id_headers == ("x-trace-id",)
    assert policy.routes == tuple(routes)


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Tenant": "7", "Accept-Language": "en"}, httpx2.Headers({"X-Tenant": "7"})],
    ids=["none", "mapping", "httpx2-headers"],
)
def test_http_options_copy_deep_copy_and_pickle_with_their_headers(headers: Mapping[str, str]) -> None:
    """Copy, deep-copy, pickle and turn into a dict the options, whatever headers they hold, none at all included.

    They held the headers as a ``mappingproxy``, which neither pickles nor deep-copies, so ``HttpOptions()`` failed all
    three, and ``copy.deepcopy`` of any settings holding it. ``copy.deepcopy`` replays what ``pickle.loads`` would.
    """
    options = HttpOptions(headers=headers)
    copied = copy.deepcopy(options)

    assert (copied, copy.copy(options)) == (options, options)
    assert copied.headers == dict(headers)
    assert not isinstance(copied.headers, MutableMapping)
    assert b"HttpOptions" in pickle.dumps(options)
    assert dataclasses.asdict(options)["headers"] == dict(headers)
    assert dataclasses.replace(options, max_redirects=2).headers == dict(headers)
    assert repr(options.headers) == repr(dict(headers))


def test_http_options_headers_merge_and_copy_into_a_dict() -> None:
    """Merge the options' headers with ``|`` on either side, and copy them, into a new ``dict``, as 0.16.0's did.

    They were a ``mappingproxy``, whose ``|`` and ``copy()`` a read-only mapping of the options' own lost, so
    ``HttpOptions(headers=base.headers | {...})`` raised ``TypeError``.
    """
    base = HttpOptions(headers={"X-Client-Id": "abc"})
    headers = cast("MappingProxyType[str, str]", base.headers)  # 0.16.0's type, whose | and copy() it keeps
    merged = headers | {"X-Extra": "1"}
    assert (merged, type(merged)) == ({"X-Client-Id": "abc", "X-Extra": "1"}, dict)
    assert {"X-Client-Id": "x", "X-Extra": "1"} | headers == {"X-Client-Id": "abc", "X-Extra": "1"}
    copied = headers.copy()
    copied["X-Extra"] = "1"
    assert (type(copied), base.headers) == (dict, {"X-Client-Id": "abc"})
    assert HttpOptions(headers=headers | {"X-Extra": "1"}).headers == merged


# --- What reaches httpx2 ---


class _RecordingTransport(httpx2.AsyncHTTPTransport):
    """``httpx2.AsyncHTTPTransport`` recording the arguments the default transport is built with."""

    built: ClassVar[list[dict[str, object]]] = []

    def __init__(
        self, *, verify: ssl.SSLContext | bool, http2: bool, limits: httpx2.Limits, proxy: str | None, trust_env: bool
    ) -> None:
        """Record the arguments, then build the real transport with them."""
        self.built.append({"verify": verify, "http2": http2, "limits": limits, "proxy": proxy, "trust_env": trust_env})
        super().__init__(verify=verify, http2=http2, limits=limits, proxy=proxy, trust_env=trust_env)


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Record what the next clients' default transports are built with."""
    monkeypatch.setattr(_RecordingTransport, "built", [])
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", _RecordingTransport)
    return _RecordingTransport.built


async def test_the_default_transport_reads_no_environment_and_takes_the_tls_pool_and_proxy(
    built: list[dict[str, object]],
) -> None:
    """Build the default transport with ``trust_env=False`` and the configured TLS context, pool and proxy."""
    context = ssl.create_default_context()
    limits = httpx2.Limits(max_connections=50, max_keepalive_connections=10)
    proxy = "http://proxy.example.test:3128"
    client = Client(
        base_url=_BASE, policy=CallPolicy(rate=_RATE), http=HttpOptions(ssl_context=context, limits=limits, proxy=proxy)
    )
    await client.aclose()

    assert built == [{"verify": context, "http2": True, "limits": limits, "proxy": proxy, "trust_env": False}]


async def test_the_default_transport_verifies_tls_by_default(built: list[dict[str, object]]) -> None:
    """Verify certificates with the default context, and use the default pool, when nothing else is configured."""
    client = Client(base_url=_BASE, policy=CallPolicy(rate=_RATE))
    await client.aclose()

    assert built == [{"verify": True, "http2": True, "limits": DEFAULT_LIMITS, "proxy": None, "trust_env": False}]


# --- Cookies ---


def _setting_a_cookie() -> Script:
    """Return a network whose first answer sets a cookie."""
    return Script(httpx2.Response(200, headers={"Set-Cookie": "session=abc; Path=/"}), 200)


async def test_no_cookie_a_response_sets_is_sent_back_by_default() -> None:
    """Keep no cookie jar by default, so a cookie set by one response never rides the next request."""
    script = _setting_a_cookie()
    client = _client(script)
    await client.get("a", expect=nothing)
    await client.get("b", expect=nothing)

    assert "cookie" not in script.sent[1].headers


async def test_cookies_true_keeps_httpx2s_jar() -> None:
    """Send a set cookie back with ``cookies=True``."""
    script = _setting_a_cookie()
    client = _client(script, http=HttpOptions(cookies=True))
    await client.get("a", expect=nothing)
    await client.get("b", expect=nothing)

    assert script.sent[1].headers["cookie"] == "session=abc"


async def test_a_caller_set_cookie_header_is_still_sent() -> None:
    """Disable only the jar: a ``Cookie`` header the caller sets is sent as it is."""
    script = Script()
    await _client(script).get("a", expect=nothing, headers={"Cookie": "mine=1"})

    assert script.sent[0].headers["cookie"] == "mine=1"


# --- Redirect limit ---


async def test_max_redirects_bounds_a_redirect_chain() -> None:
    """Raise once a redirect chain exceeds ``max_redirects``."""
    script = Script(httpx2.Response(302, headers={"Location": f"{_BASE}/next"}))
    client = _client(script, policy=CallPolicy(retry=None, breaker=None), http=HttpOptions(max_redirects=1))

    with pytest.raises(TransportError, match="redirect"):
        await client.get("start", expect=nothing)
    assert len(script.sent) == 1 + 1


# --- User-Agent ---


@pytest.mark.parametrize(
    ("product", "expected"),
    [(None, DEFAULT_USER_AGENT), ("example-app/2.1", f"example-app/2.1 {DEFAULT_USER_AGENT}")],
)
async def test_the_user_agent_names_the_product_then_headgate(product: str | None, expected: str) -> None:
    """Send headgate's product tokens, after the caller's own when one is configured."""
    script = Script()
    await _client(script, http=HttpOptions(user_agent=product)).get("a", expect=nothing)

    assert script.sent[0].headers["user-agent"] == expected
    assert DEFAULT_USER_AGENT.startswith("headgate/")
    assert " httpx2/" in DEFAULT_USER_AGENT
    assert " python/" in DEFAULT_USER_AGENT


async def test_a_user_agent_header_the_caller_sets_wins() -> None:
    """Let a ``User-Agent`` in the client's headers, or a call's, replace headgate's."""
    script = Script()
    client = _client(script, http=HttpOptions(headers={"user-agent": "client-wide/1"}))
    await client.get("a", expect=nothing)
    await client.get("b", expect=nothing, headers={"User-Agent": "per-call/1"})

    assert [request.headers.get_list("user-agent") for request in script.sent] == [["client-wide/1"], ["per-call/1"]]


@pytest.mark.parametrize("name", ["User-Agent", "user-agent"])
def test_a_user_agent_given_twice_is_refused(name: str) -> None:
    """Refuse ``user_agent=`` beside a ``User-Agent`` in ``headers=``, where the header won and dropped the token."""
    message = (
        r"^user_agent= and headers= both set User-Agent: give user_agent= for a product token sent before headgate's "
        r"own, or the header for the whole of it, not both$"
    )
    with pytest.raises(ValueError, match=message):
        HttpOptions(user_agent="sdk/1", headers={name: "hdr/1"})


def test_an_uninstalled_copy_reports_an_unknown_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fall back to ``unknown`` when headgate is not installed as a distribution (a vendored copy)."""

    def missing(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert headgate_version() == "unknown"


# --- Idempotency keys ---


async def test_idempotency_keys_are_stamped_once_per_call_on_post_and_patch() -> None:
    """Stamp one key per POST or PATCH call, the same on every attempt, and none on a GET."""
    keys = iter(["k1", "k2"])
    script = Script(503, 200)
    client = _client(script, policy=CallPolicy(idempotency=IdempotencyKeys(factory=lambda: next(keys))))
    await client.post("orders", expect=nothing)
    await client.get("orders", expect=nothing)
    await client.patch("orders/1", expect=nothing)

    assert [request.headers.get("idempotency-key") for request in script.sent] == ["k1", "k1", None, "k2"]


async def test_a_calls_own_idempotency_key_is_used_under_the_configured_header() -> None:
    """Send a call's ``idempotency_key=`` under the policy's header, or the standard one without a policy."""
    script = Script()
    await _client(script, policy=CallPolicy(idempotency=IdempotencyKeys(header="X-Request-Key"))).put(
        "orders/1", expect=nothing, idempotency_key=_KEY
    )
    await _client(script).delete("orders/1", expect=nothing, idempotency_key=_KEY)

    assert script.sent[0].headers["x-request-key"] == _KEY
    assert script.sent[1].headers["idempotency-key"] == _KEY


async def test_an_idempotency_key_the_caller_set_in_headers_is_kept() -> None:
    """Keep a key the caller already put in ``headers=``, rather than replacing it with a generated one."""
    script = Script()
    client = _client(script, policy=CallPolicy(idempotency=IdempotencyKeys(factory=lambda: "generated")))
    await client.post("orders", expect=nothing, headers={"Idempotency-Key": _KEY})

    assert script.sent[0].headers["idempotency-key"] == _KEY


@pytest.mark.parametrize(
    ("keys", "header", "shown"),
    [
        (None, "idempotency-KEY", "Idempotency-Key"),
        (IdempotencyKeys(header="X-Request-Key"), "x-request-key", "X-Request-Key"),
    ],
    ids=["standard-header", "policy-header"],
)
async def test_an_idempotency_key_given_twice_at_the_call_is_refused(
    keys: IdempotencyKeys | None, header: str, shown: str
) -> None:
    """Refuse ``idempotency_key=`` beside the key's header in the call's own ``headers=``, in any case, unsent.

    The header's key was sent, and ``idempotency_key=`` silently dropped.
    """
    script = Script()
    client = _client(script, policy=CallPolicy(idempotency=keys))
    message = rf"^idempotency_key= and headers= both set {shown}: give the key once, as idempotency_key= or in "
    with pytest.raises(ValueError, match=message + "headers=, not both$"):
        await client.post("orders", expect=nothing, headers={header: "a"}, idempotency_key="b")
    with pytest.raises(ValueError, match=message):
        async with client.stream("orders", method="PUT", headers={header: "a"}, idempotency_key="b"):
            pass

    assert script.sent == []


async def test_a_calls_idempotency_key_wins_over_a_views_and_the_clients_header() -> None:
    """Send the call's ``idempotency_key=`` over the header a view or the client sets, as every call option wins.

    The view's or the client's header was sent, and the call's own key silently dropped.
    """
    script = Script()
    client = _client(script, http=HttpOptions(headers={"Idempotency-Key": "client"}))
    await client.post("orders", expect=nothing, idempotency_key=_KEY)
    await client.with_options(headers={"Idempotency-Key": "view"}).post("orders", expect=nothing, idempotency_key=_KEY)
    await client.post("orders", expect=nothing)

    assert [request.headers.get_list("idempotency-key") for request in script.sent] == [[_KEY], [_KEY], ["client"]]


#: Why a GET or a HEAD takes no idempotency key, as each refusal says it.
_SAFE = "{method} is safe: sending it again changes nothing, so a key means nothing on it; leave idempotency_key= out$"


async def test_a_get_or_a_head_refuses_an_idempotency_key_where_it_is_given() -> None:
    """Refuse ``idempotency_key=`` on a GET or a HEAD, a verb's or a stream's, naming the method, unsent.

    A key was sent on each, where it means nothing: re-sending a safe request is safe without one.
    """
    script = Script()
    client = _client(script, policy=CallPolicy(idempotency=IdempotencyKeys()))
    key: Any = {"idempotency_key": _KEY}
    unexpected = "got an unexpected keyword argument 'idempotency_key': a "
    with pytest.raises(TypeError, match=rf"^get\(\) {unexpected}" + _SAFE.format(method="GET")):
        await client.get("orders", expect=nothing, **key)
    with pytest.raises(TypeError, match=rf"^head\(\) {unexpected}" + _SAFE.format(method="HEAD")):
        await client.head("orders", expect=nothing, **key)
    # The generic refusal named nothing: an event stream is a GET, so it takes no key, as get() says.
    events = r"^events\(\) got an unexpected keyword argument 'idempotency_key': events\(\) opens a GET, and a "
    with pytest.raises(TypeError, match=events + _SAFE.format(method="GET")):
        client.events("feed", **key)
    # Refused at the call, naming stream(), where it was refused only once the block was entered, naming nothing.
    for method in ("GET", "HEAD"):
        with pytest.raises(TypeError, match=rf"^stream\(\) {unexpected}" + _SAFE.format(method=method)):
            client.stream("orders", method=cast("Any", method), idempotency_key=_KEY)
    with pytest.raises(TypeError, match=rf"^stream\(\) {unexpected}" + _SAFE.format(method="GET")):
        client.stream("orders", **key)

    assert script.sent == []


async def test_every_method_that_is_not_a_get_or_a_head_sends_the_key_it_is_given() -> None:
    """Send ``idempotency_key=`` as given on a POST, PUT, PATCH, DELETE and QUERY, a verb's or a stream's."""
    script = Script()
    client = _client(script)
    for send in (client.post, client.put, client.patch, client.delete, client.query):
        await send("orders", expect=nothing, idempotency_key=_KEY)
    async with client.stream("orders", method="DELETE", idempotency_key=_KEY):
        pass

    assert [request.headers.get_list("idempotency-key") for request in script.sent] == [[_KEY]] * 6


async def test_the_default_idempotency_keys_are_random_uuids() -> None:
    """Generate a different UUID for each call by default."""
    script = Script()
    client = _client(script, policy=CallPolicy(idempotency=IdempotencyKeys()))
    await client.post("orders", expect=nothing)
    await client.post("orders", expect=nothing)

    keys = [uuid.UUID(request.headers["idempotency-key"]) for request in script.sent]
    assert keys[0] != keys[1]


def test_a_factory_is_called_for_a_call_alone() -> None:
    """Call the factory for each POST or PATCH a client sends, never where the keys are built or copied.

    It was called once where ``IdempotencyKeys`` was built, and again at each ``dataclasses.replace``: a counting
    factory lost its first key, and one that reads request scope (a ``ContextVar``) failed at import with its own
    ``LookupError``. What it returns is checked at the call, naming ``factory=``.
    """
    made: list[str] = []

    def key() -> str:
        made.append(f"k{len(made)}")
        return made[-1]

    keys = IdempotencyKeys(factory=key)
    dataclasses.replace(keys, header="X-Request-Key")
    copy.replace(keys, header="X-Request-Key")
    IdempotencyKeys(factory=contextvars.ContextVar[str]("inbound_request_key").get)

    assert made == []
    assert repr(IdempotencyKeys().factory) == "<str(uuid.uuid4())>"


# --- Routes ---


async def _call_with_deadline(deadline: float) -> None:
    """Send a GET with *deadline* as its own ``deadline=``."""
    await _client(Script(200)).get("x", expect=nothing, deadline=deadline)


async def _route_with_deadline(deadline: float) -> None:
    """Build a ``Route`` with *deadline*."""
    Route("/x", deadline=deadline)


async def _policy_with_deadline(deadline: float) -> None:
    """Build a ``CallPolicy`` with *deadline*."""
    CallPolicy(deadline=deadline)


async def _view_with_deadline(deadline: float) -> None:
    """Make a view with *deadline*."""
    _client(Script(200)).with_options(deadline=deadline)


@pytest.mark.parametrize("deadline", [0.0, -1.0, math.nan, math.inf])
@pytest.mark.parametrize(
    "where", [_call_with_deadline, _route_with_deadline, _policy_with_deadline, _view_with_deadline]
)
async def test_every_place_a_deadline_is_set_refuses_the_same_values(
    where: Callable[[float], Coroutine[None, None, None]], deadline: float
) -> None:
    """Refuse a deadline that is not positive and finite, with one message, wherever it is set."""
    with pytest.raises(
        ValueError, match=f"^{re.escape(f'deadline must be > 0 and finite, or None (got {deadline})')}$"
    ):
        await where(deadline)


async def test_a_route_gives_matching_paths_their_own_retry_policy() -> None:
    """Send a matching path under the route's retry policy and every other path under the client's."""
    script = Script(503)
    policy = CallPolicy(retry=RetryPolicy(attempts=3), routes=(Route("/reports", retry=None), Route("/x")))
    client = _client(script, policy=policy)
    with pytest.raises(UpstreamStatusError):
        await client.get("v1/reports/daily", expect=nothing)
    sends_on_the_route = len(script.sent)
    with pytest.raises(UpstreamStatusError):
        await client.get("v1/series", expect=nothing)

    assert sends_on_the_route == 1
    assert len(script.sent) - sends_on_the_route == len(("503", "503", "503"))


async def test_a_calls_retry_policy_wins_over_its_route() -> None:
    """Let a call's ``retry=RetryPolicy(...)`` win over the route's policy."""
    script = Script(503)
    client = _client(script, policy=CallPolicy(routes=(Route("/reports", retry=None),)))
    with pytest.raises(UpstreamStatusError):
        await client.get("reports", expect=nothing, retry=RetryPolicy(attempts=2))

    assert len(script.sent) == 1 + 1


# --- Option shapes the security layer will act on ---


def test_the_security_options_have_safe_defaults() -> None:
    """Trust no extra origin and allow private hosts until configured."""
    options = HttpOptions()
    assert options.security == SecurityOptions(trusted_origins=frozenset(), block_private_hosts=False, resolver=None)


class _CountingNetwork(httpx2.AsyncBaseTransport):
    """A network that counts sends and answers 200."""

    def __init__(self) -> None:
        """Start at zero."""
        self.sends = 0

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sends += 1
        return httpx2.Response(200)


async def test_a_custom_transport_is_used_as_it_is() -> None:
    """Send through a custom transport, which owns its own pool and TLS."""
    network = _CountingNetwork()
    await Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), http=HttpOptions(transport=network)).get(
        "a", expect=nothing
    )
    assert network.sends == 1


class _Delegating(httpx2.AsyncBaseTransport):
    """A transport of your own around another, whose plain ``def`` hands back the coroutine of the one it wraps."""

    def __init__(self) -> None:
        """Send through a network that counts sends."""
        self._inner = _CountingNetwork()

    @property
    def sends(self) -> int:
        """The sends the wrapped network counted."""
        return self._inner.sends

    @override
    def handle_async_request(self, request: httpx2.Request) -> CoroutineType[Any, Any, httpx2.Response]:
        return self._inner.handle_async_request(request)


class _SuperSend(_CountingNetwork):
    """A subclass whose plain ``def`` returns the coroutine ``super()``'s send makes."""

    @override
    def handle_async_request(self, request: httpx2.Request) -> CoroutineType[Any, Any, httpx2.Response]:
        return super().handle_async_request(request)


def _without_wraps[S, R](function: Callable[[S, httpx2.Request], R]) -> Callable[[S, httpx2.Request], R]:
    """Wrap a method in a plain function that calls it, as a tracing decorator written without ``functools.wraps``."""

    def traced(self: S, request: httpx2.Request) -> R:
        return function(self, request)

    return traced


class _UnwrappedSend(_CountingNetwork):
    """A network whose async send is behind a decorator that keeps no ``__wrapped__``."""

    @override
    @_without_wraps
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await super().handle_async_request(request)


class _Awaiting:
    """A decorator written as a class, whose async ``__call__`` awaits the method it holds, bound as methods are."""

    def __init__(self, method: Callable[..., Coroutine[Any, Any, httpx2.Response]]) -> None:
        """Hold *method*."""
        self._method = method

    def __get__(
        self, instance: object, owner: type | None = None
    ) -> Callable[..., CoroutineType[Any, Any, httpx2.Response]]:
        """Bind to *instance*, as a function does."""
        return self if instance is None else MethodType(self, instance)

    async def __call__(self, *args: object) -> httpx2.Response:
        """Await the method."""
        return await self._method(*args)


class _ClassDecoratedSend(_CountingNetwork):
    """A network whose async send is behind a decorator written as a class."""

    @override
    @_Awaiting
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await _CountingNetwork.handle_async_request(self, request)


@pytest.mark.parametrize(
    "build",
    [_Delegating, _SuperSend, _UnwrappedSend, _ClassDecoratedSend],
    ids=["def-returning-another-transports", "def-returning-supers", "decorator-without-wraps", "decorator-class"],
)
async def test_a_transport_whose_send_makes_what_is_awaited_is_taken_in_any_shape(
    build: Callable[[], _Delegating | _CountingNetwork],
) -> None:
    """Take a transport whose ``handle_async_request`` returns what the client awaits, whatever writes it, and send.

    Each was refused where ``HttpOptions`` was built, as not async, though it ran in 0.15.0: a plain ``def`` that hands
    back another transport's coroutine, or ``super()``'s, and an ``async def`` behind a decorator without
    ``functools.wraps`` or written as a class. A plain function is judged by what its call returns, at the call.
    """
    network = build()
    async with Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), http=HttpOptions(transport=network)) as client:
        await client.get("a", expect=nothing)
    assert network.sends == 1


def _answer_at_once(self: object, request: httpx2.Request) -> httpx2.Response:
    """Answer *request* with a 200 there and then, as a ``handle_async_request`` written with ``def`` does."""
    del self
    return httpx2.Response(200, request=request)


async def test_a_transport_whose_send_answers_at_once_fails_its_first_call_naming_it() -> None:
    """Raise ``TypeError`` naming the transport whose ``handle_async_request`` returns a response, not an awaitable.

    It failed as ``'Response' object can't be awaited``, naming no transport.
    """
    transport = type("_AtOnce", (httpx2.AsyncBaseTransport,), {"handle_async_request": _answer_at_once})()
    message = (
        r"^the transport _AtOnce returned Response from handle_async_request, which cannot be awaited: write "
        r"async def handle_async_request\(self, request\), since the client awaits the response it returns$"
    )
    async with Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), http=HttpOptions(transport=transport)) as client:
        with pytest.raises(TypeError, match=message):
            await client.get("a", expect=nothing)


class _SyncBody(httpx2.SyncByteStream):
    """A body read with ``for``, as a sync HTTP library hands one over."""

    @override
    def __iter__(self) -> Iterator[bytes]:
        yield b"{}"


class _SyncAnswer(httpx2.AsyncBaseTransport):
    """An async transport that answers with a sync body, as a wrapper of a sync HTTP library may."""

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=_SyncBody(), request=request)


async def test_a_transport_answering_with_a_sync_body_fails_the_call_naming_it() -> None:
    """Raise ``TypeError`` naming the transport for a response whose stream is sync: httpx2's own was a bare assert."""
    message = (
        r"^the transport _SyncAnswer answered with a response whose stream is _SyncBody, not an "
        r"httpx2\.AsyncByteStream: build it with content=, text= or json=, or over an httpx2\.AsyncByteStream, "
        r"since the client reads the body without blocking$"
    )
    client = Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), http=HttpOptions(transport=_SyncAnswer()))
    async with client:
        with pytest.raises(TypeError, match=message):
            await client.get("a", expect=nothing)


def test_an_installed_copy_reports_its_distributions_version() -> None:
    """Report the version the installed ``headgate`` distribution declares."""
    assert headgate_version() == importlib.metadata.version("headgate")


@pytest.mark.parametrize(
    ("value", "named"),
    [
        (str, "the class str"),
        (list[int], "the type list[int]"),
        (Rows, "the type Rows"),
        (Any, "the type Any"),
        (1, "int"),
    ],
    ids=["class", "generic", "alias", "any", "value"],
)
def test_check_kind_names_what_it_got(value: object, named: str) -> None:
    """Name a class, a type expression and a plain value apart, so a refusal says which mistake it was."""
    with pytest.raises(TypeError) as caught:
        Client(base_url=_BASE, policy=CallPolicy(rate=cast("Any", value)))
    assert str(caught.value) == f"rate= takes a Rate, such as Rate.per_second(10), a RateBudget or None (got {named})"


# Phase 4's moves: timeouts sit with the deadline, observers and middleware with the client.


def test_a_timeout_is_checked_against_the_deadline_of_its_policy() -> None:
    """Refuse a policy whose timeout is longer than its deadline where both are written, not in the client."""
    with pytest.raises(ValueError, match=r"^read timeout 120s is longer than the 60s deadline"):
        CallPolicy(timeout=Timeouts(read=120.0), deadline=60.0)
    assert CallPolicy(timeout=Timeouts(read=120.0), deadline=None).timeout == Timeouts(read=120.0)


def test_the_default_timeouts_are_fixed() -> None:
    """Refuse a new ``Timeouts.DEFAULT``, or its deletion: every client the process builds after it would send it."""
    before = Timeouts.DEFAULT
    message = r"^Timeouts\.DEFAULT is fixed: .* set a client's own with CallPolicy\(timeout=Timeouts\(\.\.\.\)\)"

    with pytest.raises(AttributeError, match=message):
        cast("Any", Timeouts).DEFAULT = Timeouts(connect=1.0, read=2.0, write=3.0, pool=4.0)
    with pytest.raises(AttributeError, match=message):
        del cast("Any", Timeouts).DEFAULT

    assert Timeouts.DEFAULT is before
    assert before == Timeouts(connect=10.0, read=30.0, write=10.0, pool=15.0)


async def test_the_type_checker_refuses_a_new_default_timeouts(tmp_path: Path) -> None:
    """Report an assignment to ``Timeouts.DEFAULT``, a final class attribute, as the type error it is."""
    code, out = await _type_errors(
        tmp_path,
        """
        from headgate import Timeouts

        Timeouts.DEFAULT = Timeouts(read=1.0)
        """,
    )

    assert code != 0, out
    assert "invalid-assignment" in out, out


@pytest.mark.parametrize("name", ["timeout", "observers", "middleware"])
def test_http_options_no_longer_take_what_moved(name: str) -> None:
    """Refuse ``HttpOptions(timeout=)``, ``observers=`` and ``middleware=``: they are the policy's and the client's."""
    moved: dict[str, Any] = {name: ()}
    with pytest.raises(TypeError, match=name):
        HttpOptions(**moved)


@pytest.mark.parametrize("name", ["observers", "middleware"])
@pytest.mark.parametrize(
    ("value", "got"),
    [("x", "str"), (object(), "object")],
    ids=["str", "lone"],
)
def test_the_client_takes_observers_and_middleware_as_sequences(name: str, value: object, got: str) -> None:
    """Refuse a lone observer or middleware, or a ``str``, where the client takes a sequence of them."""
    given: dict[str, Any] = {name: value}
    with pytest.raises(TypeError, match=rf"^{name}= takes a sequence, such as a tuple, of them \(got {got}\)$"):
        Client(base_url=_BASE, policy=CallPolicy(rate=_RATE), **given)


async def test_the_clients_observers_hear_its_calls() -> None:
    """Report a call to an observer given to the client, and run a middleware given to it on every attempt."""
    heard: list[str] = []
    seen: list[str] = []

    class _Observer:
        def notify(self, event: object) -> None:
            heard.append(type(event).__name__)

    class _Middleware:
        credential_headers: ClassVar = frozenset[str]()
        credential_params: ClassVar = frozenset[str]()

        async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
            seen.append(request.method)
            return await call_next(request)

    script = Script()
    client = Client(
        base_url=_BASE,
        policy=CallPolicy(rate=_RATE),
        http=HttpOptions(transport=script.transport()),
        observers=[_Observer()],
        middleware=[_Middleware()],
    )
    await client.get("x", expect=nothing)

    assert ("CallStarted" in heard, "CallFinished" in heard, seen) == (True, True, ["GET"])


async def test_a_policy_of_no_retries_sends_once_and_a_calls_own_policy_wins() -> None:
    """Send every call once under ``CallPolicy(retry=None)``, unless the call gives a policy of its own."""
    script = Script(503, 503, 200)
    client = _client(script, policy=CallPolicy(retry=None))

    with pytest.raises(UpstreamStatusError):
        await client.get("x", expect=nothing)
    assert len(script.sent) == 1

    await client.get("x", expect=nothing, retry=RetryPolicy(attempts=3))
    assert len(script.sent) == len(("the first call's 503", "503", "200"))


@pytest.mark.parametrize("rate", [None, "absent"], ids=["none", "absent"])
def test_no_rate_paces_nothing_of_its_own(rate: str | None) -> None:
    """Pace nothing of the client's own for ``rate=None`` and for no ``rate=`` at all, alike: no budget reads back."""
    given: dict[str, Any] = {} if rate == "absent" else {"rate": None}
    client = Client(base_url=_BASE, policy=CallPolicy(**given))

    assert budget_for(client) is None


#: ``True`` where a value of another kind goes, typed so the call type-checks.
_TRUE: Any = True

#: Each configuration value of the wrong kind, the option the refusal names, and what it says it takes. The first
#: five are review finding M22's, which used to pass construction and fail at the first request, or be misread.
_WRONG_KINDS: Final[list[tuple[Callable[[], object], str]]] = [
    (lambda: CallPolicy(idempotency=_TRUE), r"^idempotency= takes IdempotencyKeys\(\), or None"),
    (lambda: CallPolicy(routes=cast("Any", ("/x",))), r"^routes= takes a sequence of Route"),
    (lambda: HttpOptions(transport=cast("Any", httpx2.HTTPTransport())), r"^transport= takes an httpx2\.AsyncBase"),
    (lambda: HttpOptions(request_id_headers=cast("Any", "x-request-id")), r"^request_id_headers= takes a sequence"),
    (lambda: SecurityOptions(trusted_origins=cast("Any", "https://cdn.example")), r"^trusted_origins= takes a collec"),
    (lambda: CallPolicy(cache=cast("Any", "memory")), r"^cache= takes an HttpCache, or None"),
    (lambda: CallPolicy(deadline=cast("Any", "60")), r"^deadline= takes seconds, or None for no deadline"),
    (lambda: CallPolicy(deadline=_TRUE), r"^deadline= takes seconds, or None for no deadline"),
    (lambda: HttpOptions(headers=cast("Any", [("a", "b")])), r"^headers= takes a mapping of header names to str "),
    (lambda: HttpOptions(follow_redirects=cast("Any", "no")), r"^follow_redirects= takes a bool"),
    (lambda: HttpOptions(max_redirects=_TRUE), r"^max_redirects= takes a number of hops, an int"),
    (lambda: HttpOptions(max_response_bytes=cast("Any", 1.5)), r"^max_response_bytes= takes a number of bytes, an int"),
    (lambda: HttpOptions(response_check=cast("Any", "strict")), r"^response_check= takes a function of the response"),
    (lambda: HttpOptions(security=cast("Any", {})), r"^security= takes SecurityOptions\(\.\.\.\)"),
    (lambda: HttpOptions(ssl_context=_TRUE), r"^ssl_context= takes an ssl\.SSLContext, or None"),
    (lambda: HttpOptions(limits=cast("Any", 10)), r"^limits= takes httpx2\.Limits\(\.\.\.\)"),
    (lambda: HttpOptions(proxy=cast("Any", 8080)), r"^proxy= takes a proxy URL, or None"),
    (lambda: HttpOptions(user_agent=cast("Any", 1)), r"^user_agent= takes a product token, or None"),
    (lambda: HttpOptions(cookies=cast("Any", "yes")), r"^cookies= takes a bool"),
    (lambda: SecurityOptions(block_private_hosts=cast("Any", "no")), r"^block_private_hosts= takes a bool"),
    (lambda: SecurityOptions(block_private_hosts=True, resolver=cast("Any", "8.8.8.8")), r"^resolver= takes a resol"),
    (lambda: IdempotencyKeys(header=cast("Any", 1)), r"^header= takes a header name"),
    (lambda: IdempotencyKeys(factory=cast("Any", "uuid")), r"^factory= takes a function returning a fresh key"),
    (lambda: Client(base_url=cast("Any", None)), r"^base_url= takes the API root"),
    (lambda: Route(cast("Any", None)), r"^Route\(fragment\) takes path segments, such as '/exports' \(got NoneType\)$"),
    (lambda: CallPolicy(routes=cast("Any", Route("/x"))), r"^routes= takes a sequence of Route.*\(got Route\)$"),
    (lambda: Client(base_url=_BASE, policy=cast("Any", {})), r"^policy= takes CallPolicy\(\.\.\.\)"),
    (lambda: Client(base_url=_BASE, http=cast("Any", {})), r"^http= takes HttpOptions\(\.\.\.\)"),
]
_WRONG_KIND_IDS: Final = [
    "idempotency",
    "routes",
    "sync-transport",
    "request-id-str",
    "origins-str",
    "cache",
    "deadline-str",
    "deadline-bool",
    "headers",
    "follow-redirects",
    "max-redirects-bool",
    "max-response-bytes-float",
    "response-check",
    "security",
    "ssl-context",
    "limits",
    "proxy",
    "user-agent",
    "cookies",
    "allow-private-hosts",
    "resolver",
    "header",
    "factory",
    "base-url",
    "route-fragment",
    "lone-route",
    "policy",
    "http",
]


@pytest.mark.parametrize(("build", "message"), _WRONG_KINDS, ids=_WRONG_KIND_IDS)
def test_every_option_is_checked_for_its_kind(build: Callable[[], object], message: str) -> None:
    """Refuse a configuration value of the wrong kind where it is written, naming the option and what it takes."""
    with pytest.raises(TypeError, match=message):
        build()


async def _type_errors(path: Path, source: str) -> tuple[int | None, str]:
    """Type check *source* as a module in *path*; return the checker's exit code and its output."""
    module = path / "probe.py"
    module.write_text(dedent(source), encoding="utf-8")
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "ty", "check", str(module), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()
    return process.returncode, stdout.decode() + stderr.decode()


async def test_the_collections_the_refusals_suggest_type_check(tmp_path: Path) -> None:
    """Type the tuple, list or set each refusal suggests as the runtime takes it, and a sequence where order matters."""
    code, out = await _type_errors(
        tmp_path,
        """
        from headgate import CallPolicy, HttpOptions, RetryPolicy, Route, SecurityOptions
        from headgate.retry import IDEMPOTENT_METHODS
        from headgate.testing import FaultyTransport, Respond

        RetryPolicy(methods=("GET", "PUT"), statuses=(429, 503))
        RetryPolicy(methods=IDEMPOTENT_METHODS | {"POST"}, statuses=[503])
        SecurityOptions(trusted_origins=("https://cdn.example",))
        SecurityOptions(trusted_origins={"https://cdn.example"})
        HttpOptions(request_id_headers=["x-trace-id"])
        CallPolicy(routes=[Route("/exports", deadline=300.0)])
        FaultyTransport(schedule=[Respond(200), Respond(503)])
        """,
    )
    assert code == 0, out

    code, out = await _type_errors(
        tmp_path,
        """
        from headgate import CallPolicy, HttpOptions, Route

        HttpOptions(request_id_headers={"x-trace-id", "x-request-id"})
        CallPolicy(routes={Route("/exports"), Route("/exports/big")})
        """,
    )
    assert out.count("invalid-argument-type") == len(("request_id_headers", "routes")), out


def test_the_collections_hold_what_they_held() -> None:
    """Hold frozensets of the names and codes, and tuples of the sequences, in the order given, whatever was given."""
    policy = RetryPolicy(methods=["get", "PUT"], statuses=[429, 503])
    origins = SecurityOptions(trusted_origins=["https://CDN.example"]).trusted_origins
    route = Route("/exports", deadline=300.0)

    assert (policy.methods, policy.statuses) == (frozenset({"GET", "PUT"}), frozenset({429, 503}))
    assert isinstance(policy.methods, frozenset)
    assert isinstance(policy.statuses, frozenset)
    assert origins == frozenset({"https://cdn.example"})
    assert isinstance(origins, frozenset)
    assert HttpOptions(request_id_headers=["X-Trace-Id", "X-Request-Id"]).request_id_headers == (
        "x-trace-id",
        "x-request-id",
    )
    assert CallPolicy(routes=[route]).routes == (route,)


#: How each refusal of ``Client(base_url=)`` begins: what it takes.
_ABSOLUTE = r"^base_url= takes an absolute http\(s\) URL, such as 'https://api\.example\.com/v1' "
_HTTP = r"^base_url= takes an http or https URL, such as 'https://api\.example\.com/v1' "
_NO_QUERY = r"^base_url= takes a URL with no query or fragment "
_NO_USER = r"^base_url= takes a URL with no user or password "
#: The fixes a refusal names.
_ADD_SCHEME = r": start it with https:// and the host$"
_USE_PARAMS = (
    r": every call's path would be appended to it, a key there included; send a key with QueryParamAuth, other "
    r"parameters with params=$"
)
_USE_AUTH = (
    r": httpx2 would send them as an Authorization header no auth declares; use an Auth, such as StaticHeaderAuth"
)

#: Each ``base_url`` of the right kind that is no API root, and what its refusal says: what it got, and the fix.
_BAD_BASE_URLS: Final = [
    ("api.example.com", _ABSOLUTE + r"\(got 'api\.example\.com'\)" + _ADD_SCHEME),
    ("", _ABSOLUTE + r"\(got ''\)" + _ADD_SCHEME),
    ("/v1", _ABSOLUTE + r"\(got '/v1'\)" + _ADD_SCHEME),
    ("localhost:8080", _ABSOLUTE + r"\(got 'localhost:8080'\)" + _ADD_SCHEME),
    ("http://[::1", _ABSOLUTE + r"\(got 'http://\[::1'\): it is not a URL httpx2 can read$"),
    ("ftp://api.example", _HTTP + r"\(got 'ftp://api\.example'\): headgate speaks HTTP$"),
    ("https://api.example/v1?key=s3cret", _NO_QUERY + r"\(got 'https://api\.example/v1\?…'\)" + _USE_PARAMS),
    ("https://api.example/v1?k=s3cret", _NO_QUERY + r"\(got 'https://api\.example/v1\?…'\)" + _USE_PARAMS),
    ("https://api.example/v1?", _NO_QUERY + r"\(got 'https://api\.example/v1\?'\)" + _USE_PARAMS),
    ("https://api.example/v1#s3cret", _NO_QUERY + r"\(got 'https://api\.example/v1#…'\)" + _USE_PARAMS),
    ("https://user:s3cret@api.example/v1", _NO_USER + r"\(got 'https://\*\*\*@api\.example/v1'\)" + _USE_AUTH),
    # A token as the user, holding a raw "#": redacted whole before the URL is cut at its first "#".
    ("https://s3cret#x@api.example/v1", _NO_QUERY + r"\(got 'https://\*\*\*@api\.example/v1'\)" + _USE_PARAMS),
    # A password in a URL written without its scheme, or without the "//" after it, is hidden as well, and so is a
    # user name that looks like a scheme, a token's included.
    ("api_user:s3cret@api.example.com/v1", _ABSOLUTE + r"\(got '\*\*\*@api\.example\.com/v1'\)" + _ADD_SCHEME),
    ("http:u:s3cret@api.example:8080", _ABSOLUTE + r"\(got '\*\*\*@api\.example:8080'\)" + _ADD_SCHEME),
    ("svc:s3cret@api.example.com/v1", _ABSOLUTE + r"\(got '\*\*\*@api\.example\.com/v1'\)" + _ADD_SCHEME),
    ("s3cret-token:x@git.example/api/v4", _ABSOLUTE + r"\(got '\*\*\*@git\.example/api/v4'\)" + _ADD_SCHEME),
]


@pytest.mark.parametrize(("base_url", "message"), _BAD_BASE_URLS, ids=[url or "empty" for url, _ in _BAD_BASE_URLS])
def test_a_base_url_that_is_no_api_root_is_refused(base_url: str, message: str) -> None:
    """Refuse, where the client is built, a URL each call's path could not be joined onto, saying how to write it."""
    with pytest.raises(ValueError, match=message) as caught:
        Client(base_url=base_url)
    assert "s3cret" not in str(caught.value)


def test_a_base_url_httpx2_cannot_read_is_refused_without_quoting_it() -> None:
    """Refuse a URL httpx2 cannot read without its reason, which quotes the part it read, here a password."""
    with pytest.raises(ValueError, match=r"it is not a URL httpx2 can read$") as raised:
        Client(base_url="https://user:s3cret#x@api.example/v1")

    assert "s3cret" not in str(raised.value)


@pytest.mark.parametrize(
    ("origin", "shown"),
    [
        ("https://user:s3cret@cdn.example", "'https://***@cdn.example'"),
        ("https://cdn.example/?api_key=s3cret", "'https://cdn.example/…'"),
        ("https://api.telegram.example/bot123456:s3cret-token/", "'https://api.telegram.example/…'"),
        (httpx2.URL("https://cdn.example/s3cret/path"), "'https://cdn.example/…'"),
        (" https://cdn.example/s3cret", "' https://cdn.example/…'"),
        ('"https://cdn.example/s3cret"', "'\"https://cdn.example/…'"),
        ("cdn.example//bot1:s3cret/x", "'cdn.example/…'"),
        ("cdn.example:8443//bot1:s3cret/x", "'cdn.example:8443/…'"),
    ],
    ids=[
        "password",
        "query-key",
        "path-token",
        "url",
        "leading-space",
        "quoted",
        "doubled-slash",
        "port-doubled-slash",
    ],
)
def test_a_trusted_origin_that_is_no_origin_is_refused_without_its_secret(origin: str | httpx2.URL, shown: str) -> None:
    """Refuse a trusted origin with a user, a query or a path, showing its scheme and host: never a secret in them.

    An ``httpx2.URL`` is refused as its text is, where it raised a bare ``TypeError`` from the message's own code.
    """
    message = (
        rf"^trusted origin must be an http\(s\) origin such as 'https://host\[:port\]' \(got {re.escape(shown)}\)$"
    )
    with pytest.raises(ValueError, match=message) as caught:
        SecurityOptions(trusted_origins=cast("Any", frozenset({origin})))
    assert "s3cret" not in str(caught.value)


def test_a_base_url_of_many_slashes_is_refused_at_once() -> None:
    """Refuse a ``base_url`` of 200,000 slashes at once: hiding a URL's userinfo takes time in proportion to its length.

    The pattern that found the userinfo backtracked through every run of slashes, so its time grew with the square of
    the run: a second for 64,000 of them.
    """
    started = time.perf_counter()
    with pytest.raises(ValueError, match=r"^base_url= takes an absolute http\(s\) URL"):
        Client(base_url="/" * 200_000)
    assert time.perf_counter() - started < 1


def test_a_trusted_origin_of_the_wrong_kind_is_refused_without_its_secret() -> None:
    """Refuse a trusted origin given as ``bytes`` by its kind, never quoting it: it may hold a password."""
    with pytest.raises(TypeError, match=r"^trusted_origins= takes .* \(got bytes among them\)$") as caught:
        SecurityOptions(trusted_origins=cast("Any", frozenset({b"https://user:s3cret@cdn.example"})))
    assert "s3cret" not in str(caught.value)


def test_the_options_repr_shows_no_proxy_password() -> None:
    """Show a proxy URL's user and password as ``***``, which a log line or a traceback's locals would show."""
    shown = repr(HttpOptions(proxy="http://user:SECRET@proxy.example:8080"))

    assert "proxy='http://***@proxy.example:8080'" in shown
    assert "SECRET" not in shown


def test_the_options_repr_shows_no_header_value() -> None:
    """Show each default header by name, its value as ``'***'``, since a default header may carry a key."""
    options = HttpOptions(headers={"X-Api-Key": "s3cret", "Accept-Language": "en"}, max_redirects=3)

    assert repr(options).startswith(
        "HttpOptions(transport=None, headers={'X-Api-Key': '***', 'Accept-Language': '***'}, follow_redirects=True, "
        "max_redirects=3, max_response_bytes="
    )
    assert ", cookies=False, request_id_headers=('x-request-id', " in repr(options)
    assert "s3cret" not in repr(options)


@pytest.mark.parametrize("base_url", ["https://api.example.com/v1", "HTTP://127.0.0.1:8080", "https://@api.example"])
def test_an_api_root_is_taken(base_url: str) -> None:
    """Take an http(s) URL with a host, in any case, with a port, or with an empty userinfo httpx2 drops."""
    Client(base_url=base_url)


def test_a_one_shot_iterator_of_names_is_refused() -> None:
    """Refuse an iterator where names go, since reading it to check it would leave nothing to keep."""
    with pytest.raises(TypeError, match=r"^request_id_headers= takes a sequence of header names.*\(got generator\)$"):
        HttpOptions(request_id_headers=cast("Any", (name for name in ("x-trace-id",))))


def test_the_ssrf_guard_is_switched_on_by_block_private_hosts() -> None:
    """Refuse the old double negative, ``allow_private_hosts=``, and keep the guard off unless asked for."""
    old: dict[str, Any] = {"allow_private_hosts": False}
    with pytest.raises(TypeError, match="allow_private_hosts"):
        SecurityOptions(**old)
    assert SecurityOptions().block_private_hosts is False


def test_a_trusted_origin_may_be_a_url() -> None:
    """Take an ``httpx2.URL`` among the trusted origins at runtime, as main did, and normalize it as text is."""
    options = SecurityOptions(trusted_origins=cast("Any", frozenset({httpx2.URL("HTTPS://CDN.example:443/")})))
    assert options.trusted_origins == {"https://cdn.example"}
