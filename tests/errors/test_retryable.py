# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``retryable`` has one meaning: sending the call again later could succeed, and is safe as the call stands.

The retry policy's verdict decides it for a status or a network failure: the outcome is one the policy re-sends after,
and the call's method is idempotent, it carries a key the caller gave it, or none of its attempts may have been
processed. Each refusal headgate makes itself before the request leaves says ``True`` with its ``retry_after``; an error
sending again cannot cure says ``False``. The two rate-budget refusals are pinned beside the budget's own tests
(``tests/ratelimit/test_client_feedback.py`` and ``tests/integration/test_deadline.py``).
"""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import (
    Auth,
    AuthError,
    BreakerPolicy,
    CachedTokenAuth,
    CallPolicy,
    Client,
    ClientError,
    HttpOptions,
    IdempotencyKeys,
    Json,
    Minted,
    RateLimitError,
    RetryPolicy,
    SecurityOptions,
    TransportError,
    UpstreamStatusError,
    as_bytes,
    body_reader,
    nothing,
)
from headgate.breaker import BreakerRegistry
from headgate.errors import (
    CircuitOpenError,
    ForbiddenDestinationError,
    PageLimitError,
    ResponseParseError,
    ResponseTooLargeError,
)
from headgate.pagination import Offset
from headgate.retry import Backoff
from headgate.testing import ConnectFail, DropMidBody, FakeTransport, FaultyTransport, Respond
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from headgate import RequestOptions
    from headgate.testing import Reply, Step

_BASE = "https://api.example.test"
#: Retries that never wait, so a surviving status is reached at once.
_ONCE_MORE = RetryPolicy(attempts=2, backoff=Backoff(factor=0.0))
#: An upload's body.
_ORDER = Json({"qty": 1})


def _answering(status: int) -> httpx2.MockTransport:
    """Return a transport answering every request *status*, with a small body."""
    return httpx2.MockTransport(lambda _request: httpx2.Response(status, content=b"[1]"))


def _client(
    status: int, *, http: HttpOptions | None = None, breaker: BreakerPolicy | BreakerRegistry | None = None
) -> Client:
    """Return a client whose every request is answered *status*, retried once without waiting."""
    return Client(
        base_url=_BASE,
        policy=CallPolicy(retry=_ONCE_MORE, breaker=breaker),
        http=http or HttpOptions(transport=_answering(status)),
    )


async def _raised(call: Awaitable[object]) -> ClientError:
    """Return the ``ClientError`` *call* raises."""
    with pytest.raises(ClientError) as raised:
        await call
    return raised.value


def _rejected(_body: bytes) -> object:
    """Fail as a reader whose body is not what it reads."""
    msg = "not an order"
    raise ValueError(msg)


_CASES: list[tuple[str, Callable[[], Awaitable[object]], type[ClientError], bool, bool | None]] = [
    ("GET 503", lambda: _client(503).get("orders", expect=as_bytes), UpstreamStatusError, True, True),
    ("GET 429", lambda: _client(429).get("orders", expect=as_bytes), RateLimitError, True, True),
    ("GET 401", lambda: _client(401).get("orders", expect=as_bytes), AuthError, False, True),
    (
        "unkeyed POST 503",
        lambda: _client(503).post("orders", expect=nothing, body=_ORDER),
        UpstreamStatusError,
        False,
        True,
    ),
    (
        "keyed POST 503",
        lambda: _client(503).post("orders", expect=nothing, body=_ORDER, idempotency_key="k"),
        UpstreamStatusError,
        True,
        True,
    ),
    (
        "unreadable body",
        lambda: _client(200).get("orders", expect=body_reader(_rejected)),
        ResponseParseError,
        False,
        True,
    ),
    (
        "body too large",
        lambda: _client(200, http=HttpOptions(transport=_answering(200), max_response_bytes=1)).get(
            "orders", expect=as_bytes
        ),
        ResponseTooLargeError,
        False,
        True,
    ),
    (
        "private destination",
        lambda: Client(
            base_url="http://127.0.0.1",
            http=HttpOptions(transport=_answering(200), security=SecurityOptions(block_private_hosts=True)),
        ).get("orders", expect=as_bytes),
        ForbiddenDestinationError,
        False,
        False,
    ),
]


@pytest.mark.parametrize(("_name", "call", "kind", "retryable", "sent"), _CASES, ids=[case[0] for case in _CASES])
async def test_retryable_and_sent_for_each_kind_of_failure(
    _name: str, call: Callable[[], Awaitable[object]], kind: type[ClientError], *, retryable: bool, sent: bool | None
) -> None:
    """Say ``retryable`` exactly when sending again could succeed and is safe, and ``sent`` as recorded."""
    error = await _raised(call())

    assert type(error) is kind
    assert (error.retryable, error.sent) == (retryable, sent)


#: How long an open breaker here stays open.
_COOLDOWN = 3600.0


def _broken(status: int = 503) -> Client:
    """Return a client whose breaker opens on its first failure and stays open for :data:`_COOLDOWN`."""
    breaker = BreakerRegistry(BreakerPolicy(failure_threshold=1, recovery_timeout=_COOLDOWN))
    return _client(status, breaker=breaker)


async def test_an_open_breaker_is_retryable_after_its_cooldown() -> None:
    """Say ``retryable`` for a call the breaker refused unsent, with the cooldown left as ``retry_after``."""
    client = _broken()
    await _raised(client.get("orders", expect=as_bytes))

    error = await _raised(client.post("orders", expect=nothing, body=_ORDER))

    assert type(error) is CircuitOpenError
    assert (error.retryable, error.sent) == (True, False)
    assert error.retry_after is not None
    assert 0 < error.retry_after <= _COOLDOWN


async def test_a_walk_past_its_page_limit_is_not_retryable_and_sent_nothing_of_its_own() -> None:
    """Say a page budget's refusal is not retryable, and leave ``sent`` unknown: no send of it failed."""
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, json=[1]))
    client = Client(base_url=_BASE, http=HttpOptions(transport=transport))
    pages = Offset(body_reader(lambda body: [body]), items=lambda page: page, page_size=1)

    with pytest.raises(PageLimitError) as raised:
        await client.paginate("orders", pager=pages, max_pages=1).collect()

    assert (raised.value.retryable, raised.value.sent) == (False, None)


async def _resilient(
    call: Callable[[], Awaitable[object]], rescheduled: list[float | None], reported: list[str | None]
) -> None:
    """Make *call* as ``docs/errors.md``'s "Reading a failure" does, recording each reschedule and report."""
    try:
        await call()
    except ClientError as exc:
        if not exc.retryable:
            if isinstance(exc, UpstreamStatusError) and exc.problem is not None:
                reported.append(exc.problem.title)
            raise
        rescheduled.append(exc.retry_after)


async def test_the_docs_recipe_reschedules_what_can_be_sent_again_and_raises_the_rest() -> None:
    """Reschedule an open breaker's refusal and a surviving GET 503, and re-raise a surviving unkeyed POST 503."""
    rescheduled: list[float | None] = []
    reported: list[str | None] = []
    breaker = _broken()
    await _raised(breaker.get("orders", expect=as_bytes))

    await _resilient(lambda: breaker.get("orders", expect=as_bytes), rescheduled, reported)
    await _resilient(lambda: _client(503).get("orders", expect=as_bytes), rescheduled, reported)
    with pytest.raises(UpstreamStatusError) as raised:
        await _resilient(lambda: _client(503).post("orders", expect=nothing, body=_ORDER), rescheduled, reported)

    assert len(rescheduled) == len(("breaker", "GET"))
    assert rescheduled[0] is not None, "the breaker says when to come back"
    assert raised.value.sent is True, "the POST may have been processed"
    assert reported == [], "no problem detail was sent"


async def test_the_docs_recipe_reports_a_problem_detail_and_raises_it() -> None:
    """Report a refusal's RFC 9457 title, and re-raise it: a 400 is not sent again."""
    problem = httpx2.Response(
        400, json={"title": "out of credit"}, headers={"Content-Type": "application/problem+json"}
    )
    client = Client(base_url=_BASE, http=HttpOptions(transport=httpx2.MockTransport(lambda _request: problem)))
    rescheduled: list[float | None] = []
    reported: list[str | None] = []

    with pytest.raises(UpstreamStatusError):
        await _resilient(lambda: client.get("orders", expect=as_bytes), rescheduled, reported)

    assert (rescheduled, reported) == ([], ["out of credit"])


# The call's own verdict: a key counts when the caller gave it, and a redirect's hop is judged as the call.


def _keyed_client(transport: httpx2.AsyncBaseTransport) -> Client:
    """Return a client whose policy keys every POST, retried once without waiting, over *transport*."""
    return Client(
        base_url=_BASE,
        policy=CallPolicy(retry=_ONCE_MORE, idempotency=IdempotencyKeys()),
        http=HttpOptions(transport=transport),
    )


async def test_a_post_keyed_by_the_policy_that_outlasts_its_retries_is_not_retryable() -> None:
    """Say a POST the policy keyed is not retryable once it may have been processed: a later call gets another key.

    The key made the call's own retry safe, and both sends carried it; the message says nothing of a missing key.
    """
    fake = FakeTransport().reply("POST", "/orders", 503)

    error = await _raised(_keyed_client(fake).post("orders", expect=nothing, body=_ORDER))

    assert (error.retryable, error.sent) == (False, True)
    assert len(fake.calls) == len(("first", "retry"))
    assert len({request.headers["Idempotency-Key"] for request in fake.calls}) == 1
    assert str(error) == "[api.example.test] transient 503 for POST orders (status=503)"


@pytest.mark.parametrize(
    "schedule",
    [
        pytest.param([Respond(503), ConnectFail()], id="then-unsent"),
        pytest.param([Respond(503), Respond(425)], id="then-too-early"),
    ],
)
async def test_a_policy_keyed_post_is_judged_by_every_attempt_not_its_last(schedule: list[Step]) -> None:
    """Keep a policy-keyed POST unretryable once any attempt may have been processed, whatever its last one proves."""
    error = await _raised(_keyed_client(FaultyTransport(schedule=schedule)).post("orders", expect=nothing, body=_ORDER))

    assert (error.retryable, error.sent) == (False, True)


@pytest.mark.parametrize(
    "schedule",
    [
        pytest.param([ConnectFail(), ConnectFail()], id="never-connected"),
        pytest.param([Respond(425), Respond(425)], id="too-early"),
    ],
)
async def test_a_post_no_attempt_of_which_was_processed_stays_retryable(schedule: list[Step]) -> None:
    """Say a POST is retryable when every attempt is proven unprocessed, whatever key it carries."""
    error = await _raised(_keyed_client(FaultyTransport(schedule=schedule)).post("orders", expect=nothing, body=_ORDER))

    assert error.retryable is True


_CALLERS_KEYS: list[RequestOptions] = [
    {"body": _ORDER, "idempotency_key": "k"},
    {"body": _ORDER, "headers": {"Idempotency-Key": "k"}},
]


@pytest.mark.parametrize("options", _CALLERS_KEYS, ids=["idempotency_key", "headers"])
async def test_a_post_carrying_the_callers_key_that_outlasts_its_retries_is_retryable(options: RequestOptions) -> None:
    """Say a POST is retryable when the caller gave its key, which a rescheduled call sends again."""
    fake = FakeTransport().reply("POST", "/orders", 503)

    error = await _raised(_keyed_client(fake).post("orders", expect=nothing, **options))

    assert error.retryable is True
    assert {request.headers["Idempotency-Key"] for request in fake.calls} == {"k"}


def _dropped(request: httpx2.Request) -> httpx2.Response:
    """Drop the connection before answering *request*."""
    msg = "connection reset"
    raise httpx2.ReadError(msg, request=request)


def _refused(request: httpx2.Request) -> httpx2.Response:
    """Refuse the connection before any byte of *request* is written."""
    msg = "connection refused"
    raise httpx2.ConnectError(msg, request=request)


_SEE_OTHER = httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": "/orders/1"})


@pytest.mark.parametrize(
    "hop",
    [
        pytest.param(503, id="503"),
        pytest.param(_dropped, id="dropped"),
        pytest.param(_refused, id="refused"),
        pytest.param(425, id="too-early"),
    ],
)
async def test_a_post_whose_redirect_fails_is_judged_as_the_post(hop: Reply) -> None:
    """Judge a failure of the GET a 303 made of a POST as the POST: it was processed, so it is not retryable.

    The GET is re-sent as any GET is, and the message blames no method for a re-send it made. A GET refused before it
    was written, or answered 425, proves only that the GET was not processed, not the POST the 303 answered.
    """
    fake = FakeTransport().reply("POST", "/orders", _SEE_OTHER).reply("GET", "/orders/1", hop)
    client = _client(503, http=HttpOptions(transport=fake))

    error = await _raised(client.post("orders", expect=nothing, body=_ORDER))

    assert (error.retryable, error.sent) == (False, True)
    assert [request.method for request in fake.calls] == ["POST", "GET", "GET"]
    assert "not re-sent" not in str(error)


async def test_a_post_carrying_the_callers_key_whose_redirect_fails_is_retryable() -> None:
    """Judge the GET a 303 made of a POST the caller keyed as that POST: sending it again under its key is safe."""
    fake = FakeTransport().reply("POST", "/orders", _SEE_OTHER).reply("GET", "/orders/1", 503)
    client = _client(503, http=HttpOptions(transport=fake))

    error = await _raised(client.post("orders", expect=nothing, body=_ORDER, idempotency_key="k"))

    assert error.retryable is True


async def test_a_redirects_failure_is_judged_by_the_calls_own_method() -> None:
    """Judge the GET a 303 made of a POST by the POST's method: a policy that treats POSTs as idempotent says retryable.

    That policy re-sends no GET, which its ``methods`` leave out, but the call it judges is the POST.
    """
    policy = RetryPolicy(attempts=2, methods=frozenset({"POST"}), backoff=Backoff(factor=0.0))
    fake = FakeTransport().reply("POST", "/orders", _SEE_OTHER).reply("GET", "/orders/1", 503)
    client = Client(base_url=_BASE, policy=CallPolicy(retry=policy), http=HttpOptions(transport=fake))

    error = await _raised(client.post("orders", expect=nothing, body=_ORDER))

    assert error.retryable is True
    assert [request.method for request in fake.calls] == ["POST", "GET"]


async def test_a_get_whose_redirect_fails_stays_retryable() -> None:
    """Judge the GET a 302 sends a GET to as the GET it is: retryable."""
    moved = httpx2.Response(httpx2.codes.FOUND, headers={"Location": "/orders/1"})
    fake = FakeTransport().reply("GET", "/orders", moved).reply("GET", "/orders/1", 503)
    client = _client(503, http=HttpOptions(transport=fake))

    error = await _raised(client.get("orders", expect=nothing))

    assert error.retryable is True


# An answer a server gives without taking the request: a 401 an auth re-sends after, a 307 or 308.


class _Remints(CachedTokenAuth):
    """Mints a fresh token whenever asked, so a 401 on the stale one it is seeded with is answered by a re-send."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield Minted("fresh", 3600.0)


async def test_a_post_whose_auth_re_send_never_connected_is_retryable() -> None:
    """Say a POST is retryable when the server refused it 401 and the auth's re-send failed before writing a byte.

    A 401 says the request was not applied, so no send of the call was processed: sending it again is safe.
    """
    network = FaultyTransport(schedule=[Respond(401), ConnectFail(), ConnectFail()])
    client = Client(
        base_url=_BASE,
        auth=premint(_Remints(), "stale"),
        policy=CallPolicy(retry=_ONCE_MORE),
        http=HttpOptions(transport=network),
    )

    error = await _raised(client.post("orders", expect=nothing, body=_ORDER))

    assert type(error) is TransportError
    assert (error.retryable, error.sent) == (True, True)
    assert [call.headers["Authorization"] for call in network.calls] == ["Bearer stale", "Bearer fresh", "Bearer fresh"]
    assert [call.bytes_sent for call in network.calls[1:]] == [0, 0], "neither re-send wrote a byte"


@pytest.mark.parametrize("status", [httpx2.codes.TEMPORARY_REDIRECT, httpx2.codes.PERMANENT_REDIRECT])
async def test_a_post_redirected_elsewhere_whose_next_send_never_connected_is_retryable(status: int) -> None:
    """Say a POST is retryable when a 307 or 308 asked for it elsewhere and the send there failed before writing.

    The redirect asks for the same request at another URI, so no server took it: it is as safe to send again as a
    POST that never connected.
    """
    moved = Respond(status, headers={"Location": "/orders/1"})
    network = FaultyTransport(schedule=[moved, ConnectFail(), ConnectFail()])

    error = await _raised(_client(503, http=HttpOptions(transport=network)).post("orders", expect=nothing, body=_ORDER))

    assert type(error) is TransportError
    assert (error.retryable, error.sent) == (True, True)
    assert [httpx2.URL(call.url).path for call in network.calls] == ["/orders", "/orders/1", "/orders/1"]
    assert [call.bytes_sent for call in network.calls[1:]] == [0, 0], "neither send there wrote a byte"


async def test_a_post_redirected_elsewhere_that_was_answered_there_is_not_retryable() -> None:
    """Keep a POST unretryable once the server a 307 sent it to may have taken it: its 503 came after the write."""
    moved = Respond(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": "/orders/1"})
    network = FaultyTransport(schedule=[moved, Respond(503)])

    error = await _raised(_client(503, http=HttpOptions(transport=network)).post("orders", expect=nothing, body=_ORDER))

    assert (error.retryable, error.sent) == (False, True)


# A hop an auth flow sends for itself fails: judged by the call as it stands, and by the hop's own sends.

#: Where every mint and exchange here sends its hop.
_EXCHANGE_URL = "https://login.example.test/token"


class _MintsByHop(CachedTokenAuth):
    """Mints with one hop, failing on an error status as a mint that calls ``raise_for_status`` does."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        response = yield httpx2.Request("POST", _EXCHANGE_URL)
        response.raise_for_status()
        yield Minted("fresh", 3600.0)


class _ReAuthenticates(Auth):
    """An auth of one's own that answers a 401 with a token exchange of its own, then sends the request again."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"session"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer old"
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            yield self.own_request(httpx2.Request("POST", _EXCHANGE_URL))
            request.headers["Authorization"] = "Bearer new"
            yield request


class _Rebuilds(Auth):
    """An auth of one's own that sends the call's request rebuilt, keeping the call's extensions."""

    credential_headers: ClassVar = frozenset({"x-api-key"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"key"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        headers = request.headers.copy()
        headers["X-Api-Key"] = "key"
        yield httpx2.Request(
            request.method, request.url, headers=headers, content=request.content, extensions=request.extensions
        )


def _over(network: FaultyTransport, auth: Auth, policy: CallPolicy | None = None) -> Client:
    """Return a client with *auth* over *network*, re-sending once without waiting unless *policy* says otherwise.

    It trusts the token host, so an exchange of a flow's own goes to it.
    """
    trusting = SecurityOptions(trusted_origins=frozenset({"https://login.example.test"}))
    return Client(
        base_url=_BASE,
        auth=auth,
        policy=policy or CallPolicy(retry=_ONCE_MORE),
        http=HttpOptions(transport=network, security=trusting),
    )


@pytest.mark.parametrize(
    ("mint", "kind"),
    [
        pytest.param(ConnectFail(), TransportError, id="hop-refused"),
        pytest.param(Respond(503), UpstreamStatusError, id="503"),
    ],
)
async def test_a_re_mint_after_the_post_may_have_been_processed_is_not_retryable(
    mint: Step, kind: type[ClientError]
) -> None:
    """Judge a re-mint's failure by the call as it stands: its POST may have been processed, under the policy's key.

    The first send was answered 503, the policy re-sent it under its own key, that send was answered 401, and the
    re-mint failed: rescheduling the call would send the POST again under another key.
    """
    network = FaultyTransport(schedule=[Respond(503), Respond(401), mint, mint])
    policy = CallPolicy(retry=_ONCE_MORE, idempotency=IdempotencyKeys())
    client = _over(network, premint(_MintsByHop(), "seeded"), policy)

    error = await _raised(client.post("orders", expect=nothing, body=_ORDER))

    assert type(error) is kind
    assert (error.retryable, error.sent) == (False, True)


async def test_an_own_request_after_a_303_took_the_post_is_not_retryable() -> None:
    """Judge an auth's own exchange that failed after a 303 took the POST by the call: not retryable.

    The flow answers the 303's GET's 401 with an exchange of its own, which goes out as it was yielded.
    """
    see_other = Respond(303, headers={"Location": "/orders/1"})
    network = FaultyTransport(schedule=[see_other, Respond(401), ConnectFail(), ConnectFail()])

    error = await _raised(_over(network, _ReAuthenticates()).post("orders", expect=nothing, body=_ORDER))

    assert type(error) is TransportError
    assert (error.retryable, error.sent) == (False, True)


async def test_a_rebuilt_post_the_server_took_before_the_connection_dropped_is_not_retryable() -> None:
    """Judge a request an auth flow sent in the call's place by its sends: this one is the call's POST, rebuilt."""
    network = FaultyTransport(schedule=[DropMidBody(after_bytes=1_000_000)])

    error = await _raised(_over(network, _Rebuilds()).post("orders", expect=nothing, body=_ORDER))

    assert type(error) is TransportError
    assert error.retryable is False


@pytest.mark.parametrize(
    "hop",
    [
        pytest.param(ConnectFail(), id="refused"),
        pytest.param(DropMidBody(after_bytes=1_000_000), id="dropped-after-writing"),
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_a_mint_hops_failure_before_anything_of_the_call_was_sent_stays_retryable(method: str, hop: Step) -> None:
    """Say a call whose mint failed is retryable, whatever its method and whatever the hop sent: nothing of it was.

    A mint's hop is never the call's request, so a token request the server may have taken leaves the call as it was.
    """
    client = _over(FaultyTransport(schedule=[hop, hop]), _MintsByHop())

    call = (
        client.get("orders", expect=nothing) if method == "GET" else client.post("orders", expect=nothing, body=_ORDER)
    )
    error = await _raised(call)

    assert (type(error), error.retryable, error.sent) == (TransportError, True, False)


# A request hook's failure on a redirect's hop: nothing of that hop was written.


async def _resolves(host: str, port: int) -> tuple[str, ...]:
    """Resolve every host to a public address, but ``nowhere.example.test``, which does not resolve."""
    del port
    if host == "nowhere.example.test":
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    return ("93.184.216.34",)


@pytest.mark.parametrize(
    ("status", "retryable"),
    [pytest.param(307, True, id="307-asked-for-it-elsewhere"), pytest.param(303, False, id="303-took-the-POST")],
)
async def test_a_redirect_whose_host_does_not_resolve_is_judged_as_the_call_stands(
    status: int, *, retryable: bool
) -> None:
    """Judge a redirect's hop the SSRF guard's lookup refused before it was sent as one that wrote nothing.

    The lookup runs in a request hook, before the hop's first attempt: after a 307 the call is as safe to send again as
    when the new host refuses the connection, and after a 303 that took the POST it is not.
    """
    moved = httpx2.Response(status, headers={"Location": "https://nowhere.example.test/orders"})
    fake = FakeTransport().reply("POST", "/orders", moved)
    security = SecurityOptions(block_private_hosts=True, resolver=_resolves)
    client = Client(
        base_url=_BASE, policy=CallPolicy(retry=_ONCE_MORE), http=HttpOptions(transport=fake, security=security)
    )

    error = await _raised(client.post("orders", expect=nothing, body=_ORDER))

    assert type(error) is TransportError
    assert "could not resolve nowhere.example.test" in str(error)
    assert (error.retryable, error.sent) == (retryable, True)
