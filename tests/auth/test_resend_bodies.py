# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""An auth's one re-send on a 401: what it costs, and when the server's answer rules it out.

httpx2 reads in full every response an auth flow answers with another request, below the client's
``max_response_bytes`` cap, so an auth drops the 401's body before re-sending, as a followed redirect's is dropped. A
``CachedTokenAuth`` under a headgate client does not buffer the call's body for that re-send either: a body that can be
sent again (bytes, a factory) is re-sent, and a one-shot stream is not, so a large upload is never held in memory.

Once a redirect that changed the call's method (a POST a 303 made a GET) carried the call's request to an answer, the
server answered the call: sending the POST again would repeat what it did, an order placed twice. ``SigningAuth`` and
``CachedTokenAuth`` send nothing again then; an auth of one's own that yields the call's own request again has the
redirected GET sent in its place, with the credential the yield carries, and whatever else it yields goes as it is.
"""

from __future__ import annotations

import asyncio
import itertools
from abc import abstractmethod
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest

from headgate import (
    Auth,
    AuthError,
    CachedTokenAuth,
    Client,
    HttpOptions,
    Json,
    Minted,
    Raw,
    SecurityOptions,
    SigningAuth,
)
from headgate._responses import as_bytes, nothing
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

_BASE = "https://api.example"
#: The client's response cap in these tests, far below the 401 body.
_CAP = 1024
#: The 401 body's chunks, each one cap's worth.
_CHUNKS = 64


class _Signer(SigningAuth):
    """Signs with a fixed header."""

    credential_headers: ClassVar = frozenset({"X-Signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["X-Signature"] = "sig"


class _Minting(CachedTokenAuth):
    """Mints ``fresh`` whenever asked; tests seed it a stale token first."""

    def __init__(self) -> None:
        """Count the mints."""
        super().__init__()
        self.mints = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        yield Minted("fresh", 3600.0)


class _Counted(httpx2.AsyncByteStream):
    """A body of *chunks* chunks of one cap each, counting the chunks read from it."""

    def __init__(self, chunks: int) -> None:
        """Nothing read yet."""
        self.read = 0
        self._chunks = chunks

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self._chunks):
            self.read += 1
            yield b"x" * _CAP


class _Network(httpx2.AsyncBaseTransport):
    """Answers the first request 401 with a large body, and the rest *final* with a small one; records what it got."""

    def __init__(self, *, final: int = httpx2.codes.UNAUTHORIZED, large: bool = True) -> None:
        """Answer the re-send with *final*, and the first request with a large body unless *large* is false."""
        self.bodies: list[_Counted] = []
        self.sent: list[bytes] = []
        self.bearers: list[str | None] = []
        self.produced_before_send: list[int] = []
        self._final = final
        self._large = large

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.produced_before_send.append(len(_PRODUCED))
        self.sent.append(await request.aread())
        self.bearers.append(request.headers.get("Authorization"))
        status = httpx2.codes.UNAUTHORIZED if not self.bodies else self._final
        body = _Counted(_CHUNKS if self._large and not self.bodies else 0)
        self.bodies.append(body)
        return httpx2.Response(status, stream=body)


#: The chunks a test's one-shot upload has produced so far.
_PRODUCED: list[bytes] = []


@pytest.fixture(autouse=True)
def _nothing_produced() -> None:
    _PRODUCED.clear()


def _client(auth: Auth, network: httpx2.AsyncBaseTransport) -> Client:
    # The token host the flows here exchange with is trusted, so their exchanges go to it.
    security = SecurityOptions(trusted_origins=frozenset({"https://login.example"}))
    return Client(
        base_url=_BASE,
        auth=auth,
        http=HttpOptions(transport=network, max_response_bytes=_CAP, security=security),
    )


@pytest.mark.parametrize("auth", [_Signer, lambda: premint(_Minting(), "stale")], ids=["signing", "cached-token"])
async def test_the_401_an_auth_re_sends_after_is_not_read(auth: Callable[[], Auth]) -> None:
    """Drop the first 401's body unread before the re-send, instead of reading it in full past the cap."""
    network = _Network()
    async with _client(auth(), network) as client:
        with pytest.raises(AuthError):
            await client.get("orders", expect=nothing)

    assert network.bodies[0].read == 0


async def _upload() -> AsyncIterator[bytes]:
    for chunk in (b"part-1,", b"part-2"):
        _PRODUCED.append(chunk)
        yield chunk


async def test_a_token_auth_streams_a_one_shot_upload_and_does_not_re_send_it() -> None:
    """Send a one-shot stream as it is produced, and answer its 401 without a re-send, forgetting the stale token."""
    auth = premint(_Minting(), "stale")
    network = _Network(large=False)
    async with _client(auth, network) as client:
        with pytest.raises(AuthError):
            await client.post("orders", body=Raw(_upload()), expect=nothing)
        with pytest.raises(AuthError):
            await client.get("orders", expect=nothing)

    assert network.produced_before_send[0] == 0, "nothing was buffered before the send"
    assert network.sent[0] == b"part-1,part-2"
    assert network.bearers == ["Bearer stale", "Bearer fresh"], "no re-send; the next call minted in its place"


async def test_a_token_auth_re_sends_a_body_built_by_a_factory_in_full() -> None:
    """Re-send a factory's body after the re-mint, built afresh, since it can be sent again."""
    network = _Network(final=httpx2.codes.OK)
    async with _client(premint(_Minting(), "stale"), network) as client:
        await client.post("orders", body=Raw(_upload), expect=nothing)

    assert network.sent == [b"part-1,part-2", b"part-1,part-2"]


class _HoldsAnswers(_Network):
    """Answers 401, but only once *count* requests have arrived, so they are all sent before any answer is read."""

    def __init__(self, count: int) -> None:
        """Hold the answers until *count* requests arrived."""
        super().__init__(large=False)
        self._count = count
        self._arrived = asyncio.Event()

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(await request.aread())
        if len(self.sent) == self._count:
            self._arrived.set()
        await self._arrived.wait()
        return httpx2.Response(httpx2.codes.UNAUTHORIZED)


async def test_concurrent_one_shot_uploads_rejected_together_each_reach_the_caller() -> None:
    """Answer each one-shot upload's 401 as itself, the second finding the stale token already dropped."""
    auth = premint(_Minting(), "stale")
    network = _HoldsAnswers(2)
    async with _client(auth, network) as client:
        results = await asyncio.gather(
            *(client.post("orders", body=Raw(_upload()), expect=nothing) for _ in range(2)), return_exceptions=True
        )

    assert [type(result) for result in results] == [AuthError, AuthError]
    assert auth.mints == 0


#: The order a call places, answered with a redirect.
_ORDER = Json({"qty": 1})


#: What ``/orders/1`` answers in the redirect tests: a 401 challenging a digest, with a body of its own.
_CHALLENGED = {"WWW-Authenticate": 'Digest realm="api", nonce="abc", qop="auth"'}
_REJECTION = b'{"error": "expired"}'


def _redirected(status: int, sent: list[tuple[str, str, str | None]]) -> httpx2.MockTransport:
    """Answer ``/orders`` with a *status* redirect to ``/orders/1``, which answers 401; record each send.

    Each send is recorded as its method, its path and the bearer it carried.
    """

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.path, request.headers.get("Authorization")))
        if request.url.path == "/orders":
            return httpx2.Response(status, headers={"Location": f"{_BASE}/orders/1"})
        return httpx2.Response(httpx2.codes.UNAUTHORIZED, headers=_CHALLENGED, content=_REJECTION)

    return httpx2.MockTransport(answer)


class _Digest(Auth, httpx2.DigestAuth):
    """The auth guide's digest auth: httpx2's own flow, which answers a 401's challenge by sending the call again."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"user:pass"


@pytest.mark.parametrize(
    "auth",
    [_Signer, lambda: premint(_Minting(), "stale"), lambda: _Digest("user", "pass")],
    ids=["signing", "cached-token", "digest"],
)
@pytest.mark.parametrize(
    ("method", "status", "re_sent"),
    [
        pytest.param("POST", httpx2.codes.SEE_OTHER, False, id="post-303"),
        pytest.param("POST", httpx2.codes.FOUND, False, id="post-302"),
        pytest.param("POST", httpx2.codes.MOVED_PERMANENTLY, False, id="post-301"),
        pytest.param("PUT", httpx2.codes.SEE_OTHER, False, id="put-303"),
        pytest.param("POST", httpx2.codes.TEMPORARY_REDIRECT, True, id="post-307"),
        pytest.param("POST", httpx2.codes.PERMANENT_REDIRECT, True, id="post-308"),
        pytest.param("PUT", httpx2.codes.MOVED_PERMANENTLY, True, id="put-301"),
        pytest.param("GET", httpx2.codes.SEE_OTHER, True, id="get-303"),
        pytest.param("GET", httpx2.codes.FOUND, True, id="get-302"),
    ],
)
async def test_a_401_is_re_sent_only_to_a_redirect_that_kept_the_calls_method(
    auth: Callable[[], Auth], method: str, status: int, *, re_sent: bool
) -> None:
    """Re-send the call on a 401 its redirect got only when the redirect sent it on as it was, method and body.

    A 301, 302 or 303 that made a POST a GET left the server's answer to the POST behind it: the POST was re-sent after
    the GET's 401, so an order the server had processed was placed twice; any auth's flow that answers a 401 by
    sending the call again did it, the guide's digest auth among them. The 401 reaches the caller with its body.
    """
    sent: list[tuple[str, str, str | None]] = []
    options = {} if method == "GET" else {"body": _ORDER}
    async with _client(auth(), _redirected(status, sent)) as client:
        with pytest.raises(AuthError) as raised:
            await getattr(client, method.lower())("orders", expect=nothing, **options)

    assert [path for _, path, _ in sent].count("/orders") == (2 if re_sent else 1)
    assert _REJECTION.decode() in str(raised.value)


async def test_a_token_auth_forgets_the_stale_token_a_401_it_cannot_re_send_rejected() -> None:
    """Answer the 401 a 303's GET got without a re-send, forgetting the stale token, so the next call mints."""
    auth = premint(_Minting(), "stale")
    sent: list[tuple[str, str, str | None]] = []
    async with _client(auth, _redirected(httpx2.codes.SEE_OTHER, sent)) as client:
        for _ in range(2):
            with pytest.raises(AuthError):
                await client.post("orders", body=_ORDER, expect=nothing)

    assert [bearer for *_, bearer in sent] == ["Bearer stale"] * 2 + ["Bearer fresh"] * 2
    assert auth.mints == 1, "the fresh token's own 401 is a permissions problem: no second mint"


class _OwnAuth(Auth):
    """An auth of one's own that sends a bearer in ``Authorization``."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()
    refusal: ClassVar[int] = httpx2.codes.UNAUTHORIZED

    @override
    def credential_identity(self) -> bytes:
        return b"own"


class _OwnFlow(_OwnAuth):
    """Sends the call with a stale bearer, and answers its refusal (401, or *refusal*) as :meth:`answer` says.

    The API takes the POST and answers 303; the GET that makes is refused unless it carries ``Bearer fresh``.
    """

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer stale"
        response = yield request
        if response.status_code == self.refusal:
            answer = self.answer(request, response)
            got = yield await anext(answer)
            while True:
                try:
                    got = yield await answer.asend(got)
                except StopAsyncIteration:
                    return

    @abstractmethod
    def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        """Yield what the flow sends on the refusal of the call, *response*; each yield is handed its response."""


class _ResendsTheGet(_OwnFlow):
    """Re-authenticates the refused GET a 303 made of the POST (``response.request``), and sends it again."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response.request.headers["Authorization"] = "Bearer fresh"
        yield response.request


class _RebuildsTheGet(_OwnFlow):
    """Sends a copy of the refused GET it builds, with the GET's extensions, re-authenticated."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        refused = response.request
        headers = refused.headers.copy()
        headers["Authorization"] = "Bearer fresh"
        yield httpx2.Request(refused.method, refused.url, headers=headers, extensions=refused.extensions)


class _ADifferentGet(_OwnFlow):
    """Sends a GET of its own to the order's other URL, re-authenticated."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        refused = response.request
        headers = refused.headers.copy()
        headers["Authorization"] = "Bearer fresh"
        url = refused.url.copy_with(path="/v2/orders/1")
        yield httpx2.Request("GET", url, headers=headers, extensions=refused.extensions)


class _ExchangeThenTheGet(_OwnFlow):
    """Exchanges for a fresh token, then sends the refused GET again with it: the usual refresh."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        refused = response.request
        token = yield self.own_request(httpx2.Request("POST", "https://login.example/token"))
        refused.headers["Authorization"] = f"Bearer {token.text}"
        yield refused


class _ExchangeThenTheCall(_OwnFlow):
    """Exchanges for a fresh token, then sends the call's own request again with it."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = yield self.own_request(httpx2.Request("POST", "https://login.example/token"))
        request.headers["Authorization"] = f"Bearer {token.text}"
        yield request


class _RebuildsTheCall(_OwnFlow):
    """Sends a copy of the call's own request it builds, with the call's extensions, re-authenticated."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        headers = request.headers.copy()
        headers["Authorization"] = "Bearer fresh"
        yield httpx2.Request(
            request.method, request.url, headers=headers, content=request.content, extensions=request.extensions
        )


class _ResendsTheGetThenTheCall(_OwnFlow):
    """Sends the refused GET again; refused once more, sends the call's own request, re-authenticated."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response.request.headers["Authorization"] = "Bearer also-stale"
        again = yield response.request
        if again.status_code == httpx2.codes.UNAUTHORIZED:
            request.headers["Authorization"] = "Bearer fresh"
            yield request


class _ResendsTheCallOn403(_OwnFlow):
    """Sends the call's own request again, re-authenticated, on a 403: the API answers an expired token so."""

    refusal: ClassVar[int] = httpx2.codes.FORBIDDEN

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer fresh"
        yield request


class _BindsToThePost(_OwnFlow):
    """Sends the call's own request again with a credential that names the POST, as a digest does."""

    @override
    async def answer(
        self, request: httpx2.Request, response: httpx2.Response
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer bound-to-POST-/orders"
        yield request


class _RevokesAfter(_OwnAuth):
    """Sends the call with a one-time bearer, then an exchange of its own revoking it, whatever the answer."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer fresh"
        yield request
        yield self.own_request(httpx2.Request("POST", "https://login.example/revoke"))


def _orders(sent: list[tuple[str, str, str | None]], refusal: int) -> httpx2.MockTransport:
    """Answer ``POST /orders`` 303 to ``/orders/1``, and that GET *refusal* unless it carries ``Bearer fresh``."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.path, request.headers.get("Authorization")))
        if request.url.host == "login.example":
            return httpx2.Response(httpx2.codes.OK, text="fresh")
        if request.method == "POST":
            return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/orders/1"})
        if request.headers.get("Authorization") != "Bearer fresh":
            return httpx2.Response(refusal, content=_REJECTION)
        return httpx2.Response(httpx2.codes.OK)

    return httpx2.MockTransport(answer)


#: The GET the 303 made, re-sent with the fresh bearer.
_FRESH_GET = ("GET", "/orders/1", "Bearer fresh")


@pytest.mark.parametrize(
    ("auth", "after"),
    [
        pytest.param(_ResendsTheGet, [_FRESH_GET], id="resends-the-get"),
        pytest.param(_RebuildsTheGet, [_FRESH_GET], id="rebuilds-the-get"),
        pytest.param(_ADifferentGet, [("GET", "/v2/orders/1", "Bearer fresh")], id="a-different-get"),
        pytest.param(_ExchangeThenTheGet, [("POST", "/token", None), _FRESH_GET], id="exchange-then-the-get"),
        pytest.param(_ExchangeThenTheCall, [("POST", "/token", None), _FRESH_GET], id="exchange-then-the-call"),
        pytest.param(_RebuildsTheCall, [_FRESH_GET], id="rebuilds-the-call"),
        pytest.param(
            _ResendsTheGetThenTheCall,
            [("GET", "/orders/1", "Bearer also-stale"), _FRESH_GET],
            id="resends-the-get-then-the-call",
        ),
        pytest.param(_ResendsTheCallOn403, [_FRESH_GET], id="resends-the-call-on-a-403"),
    ],
)
async def test_once_a_redirect_took_the_post_the_call_goes_on_as_its_get(
    auth: type[_OwnFlow], after: list[tuple[str, str, str | None]]
) -> None:
    """Send what a flow yields after the 303's GET was refused, but the call's own request as that GET: one POST.

    Ending the flow there failed flows that re-send the GET, rebuild it or exchange first, which worked; and a flow
    that sent the call's request again, after a second refusal of the GET or on a 403, placed the order twice.
    """
    sent: list[tuple[str, str, str | None]] = []
    async with _client(auth(), _orders(sent, auth.refusal)) as client:
        await client.post("orders", body=_ORDER, expect=nothing)

    assert sent == [("POST", "/orders", "Bearer stale"), ("GET", "/orders/1", "Bearer stale"), *after]


async def test_a_credential_bound_to_the_post_is_refused_on_the_get_it_goes_on_as() -> None:
    """Send the call's own request again as the 303's GET, its new credential with it: refused, the call's AuthError."""
    sent: list[tuple[str, str, str | None]] = []
    async with _client(_BindsToThePost(), _orders(sent, httpx2.codes.UNAUTHORIZED)) as client:
        with pytest.raises(AuthError):
            await client.post("orders", body=_ORDER, expect=nothing)

    assert sent == [
        ("POST", "/orders", "Bearer stale"),
        ("GET", "/orders/1", "Bearer stale"),
        ("GET", "/orders/1", "Bearer bound-to-POST-/orders"),
    ]


async def test_a_flow_still_sends_what_it_yields_after_a_redirected_calls_success() -> None:
    """Send an exchange a flow yields after its call succeeded through a 303; refuse the flow that ends on it.

    httpx2 takes a flow's last answer for the call's, so the revoke's answer would stand for the order's.
    """
    sent: list[tuple[str, str, str | None]] = []
    async with _client(_RevokesAfter(), _orders(sent, httpx2.codes.UNAUTHORIZED)) as client:
        with pytest.raises(TypeError, match=r"^_RevokesAfter\.async_auth_flow ended on its own request"):
            await client.post("orders", body=_ORDER, expect=nothing)

    assert [(method, path) for method, path, _ in sent] == [
        ("POST", "/orders"),
        ("GET", "/orders/1"),
        ("POST", "/revoke"),
    ]


class _SignsTheCallAfresh(_OwnAuth):
    """Sends a session header first; refused, drops it and signs the call's URL instead, then sends the call again."""

    credential_headers: ClassVar = frozenset({"x-session"})
    credential_params: ClassVar = frozenset({"sig"})

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["X-Session"] = "stale"
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            del request.headers["X-Session"]
            request.url = request.url.copy_set_param("sig", "fresh")
            yield request


async def test_the_get_the_call_goes_on_as_carries_the_credential_as_the_flow_left_the_call() -> None:
    """Send the 303's GET in the call's place with the declared names as the call's request carries them now.

    A header the flow dropped goes, and a parameter it set comes, with the rest of the GET's URL as it was.
    """
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if request.method == "POST":
            return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/orders/1?view=full"})
        refused = request.url.params.get("sig") != "fresh"
        return httpx2.Response(httpx2.codes.UNAUTHORIZED if refused else httpx2.codes.OK)

    async with _client(_SignsTheCallAfresh(), httpx2.MockTransport(answer)) as client:
        await client.post("orders", body=_ORDER, expect=nothing)

    *_, last = sent
    assert [(request.method, request.url.path) for request in sent] == [
        ("POST", "/orders"),
        ("GET", "/orders/1"),
        ("GET", "/orders/1"),
    ]
    assert (str(last.url), "x-session" in last.headers) == (f"{_BASE}/orders/1?view=full&sig=fresh", False)


class _StampsAToken(_OwnAuth):
    """Sends a ``token`` query parameter with its bearer; refused, stamps both afresh on the call and sends it again.

    It keeps each request a refusal came back for, as it was handed them.
    """

    credential_params: ClassVar = frozenset({"token"})

    def __init__(self) -> None:
        """Keep no refused request yet."""
        self.refused: list[httpx2.Request] = []

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer stale"
        request.url = request.url.copy_merge_params({"token": "stale"})
        response = yield request
        while response.status_code == httpx2.codes.UNAUTHORIZED:
            self.refused.append(response.request)
            request.headers["Authorization"] = "Bearer fresh"
            request.url = request.url.copy_merge_params({"token": "fresh"})
            response = yield request


@pytest.mark.parametrize(
    ("location", "sent_as"),
    [
        pytest.param("/files/1?token=one-time-download", "/files/1?token=one-time-download", id="the-servers-kept"),
        pytest.param("/files/1?part=2", "/files/1?part=2&token=fresh", id="one-it-lacks-carried"),
    ],
)
async def test_the_get_the_call_goes_on_as_keeps_a_declared_parameter_its_redirect_gave(
    location: str, sent_as: str
) -> None:
    """Keep the server's value of a declared parameter the redirect's URL holds; carry one it lacks as the call has it.

    The redirect's GET was edited in place: a presigned URL's own ``token``, named as the auth's, went out as the
    flow's, and the GET the flow was handed changed under it.
    """
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if request.method == "POST":
            return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}{location}"})
        fresh = request.headers.get("Authorization") == "Bearer fresh"
        return httpx2.Response(httpx2.codes.OK if fresh else httpx2.codes.UNAUTHORIZED)

    auth = _StampsAToken()
    async with _client(auth, httpx2.MockTransport(answer)) as client:
        await client.post("orders", body=_ORDER, expect=nothing)

    *_, last = sent
    assert [request.method for request in sent] == ["POST", "GET", "GET"]
    assert (last.method, last.url.raw_path.decode(), last.headers["Authorization"]) == ("GET", sent_as, "Bearer fresh")
    assert [request.headers["Authorization"] for request in auth.refused] == ["Bearer stale"], "left as it was handed"


#: How many polls the job answers ``pending`` before ``done``.
_PENDING_POLLS = 2


class _PollsByResending(_OwnAuth):
    """Sends the call, then its own request again for as long as the answer says ``pending``."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer t"
        response = yield request
        while await response.aread() == b"pending":
            response = yield request


async def test_a_flow_that_polls_with_the_calls_own_request_polls_the_get_the_call_goes_on_as() -> None:
    """Send the 303's GET each time a flow yields the call's own request again, as polling does: one POST, then GETs."""
    sent: list[tuple[str, str]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/jobs/1"})
        polls = sum(method == "GET" for method, _ in sent)
        return httpx2.Response(httpx2.codes.OK, content=b"pending" if polls <= _PENDING_POLLS else b"done")

    async with _client(_PollsByResending(), httpx2.MockTransport(answer)) as client:
        assert await client.post("jobs", body=_ORDER, expect=as_bytes) == b"done"

    assert sent == [("POST", "/jobs"), ("GET", "/jobs/1"), ("GET", "/jobs/1"), ("GET", "/jobs/1")]


class _EditsTheGetThenSendsTheCall(_StampsAToken):
    """Scribbles a token of its own on the refused GET it is handed, then stamps the call afresh and sends it again."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = "Bearer stale"
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            response.request.url = response.request.url.copy_merge_params({"token": "the-flows-own"})
            request.headers["Authorization"] = "Bearer fresh"
            request.url = request.url.copy_merge_params({"token": "fresh"})
            yield request


async def test_the_get_the_call_goes_on_as_is_the_one_its_redirect_gave_not_one_the_flow_edited() -> None:
    """Build the GET the call goes on as from the redirect's hop as it was sent, whatever the flow did to it since."""
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if request.method == "POST":
            return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/files/1"})
        fresh = request.headers.get("Authorization") == "Bearer fresh"
        return httpx2.Response(httpx2.codes.OK if fresh else httpx2.codes.UNAUTHORIZED)

    async with _client(_EditsTheGetThenSendsTheCall(), httpx2.MockTransport(answer)) as client:
        await client.post("orders", body=_ORDER, expect=nothing)

    *_, last = sent
    assert last.url.raw_path.decode() == "/files/1?token=fresh"


class _PollsSigningEach(_OwnAuth):
    """Polls by sending the call's own request again, signing each send with a ``sig`` of its own in the query."""

    credential_params: ClassVar = frozenset({"sig"})

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        for sig in itertools.count(1):
            request.url = request.url.copy_set_param("sig", str(sig))
            response = yield request
            if await response.aread() != b"pending":
                return


async def test_each_get_the_call_goes_on_as_is_built_afresh_for_the_credential_of_its_yield() -> None:
    """Sign every poll's GET with its own yield's ``sig``: the GET each is built from is the redirect's, untouched."""
    sent: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(f"{request.method} {request.url.raw_path.decode()}")
        if request.method == "POST":
            return httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": f"{_BASE}/jobs/1"})
        return httpx2.Response(httpx2.codes.OK, content=b"pending" if len(sent) <= _PENDING_POLLS + 1 else b"done")

    async with _client(_PollsSigningEach(), httpx2.MockTransport(answer)) as client:
        await client.post("jobs", body=_ORDER, expect=nothing)

    assert sent == ["POST /jobs?sig=1", "GET /jobs/1", "GET /jobs/1?sig=2", "GET /jobs/1?sig=3"]
