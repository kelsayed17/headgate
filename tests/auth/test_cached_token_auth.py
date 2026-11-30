# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``CachedTokenAuth``: the shared token-cache policy, tested without a provider.

A counting fake stands in for the token exchange, so caching, the expiry margin, the single 401 re-mint and the
fresh-token rule are pinned independently of any provider's request shape. Where a test needs time to pass, its auth
is built under ``TestClock.install()``, so the token's lifetime runs on the test clock.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import math
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, cast, override

import httpx2
import pytest

from headgate import AuthError, Client, HttpOptions, TransportError, _auth
from headgate._auth import AUTH_HOP, FRESH_TOKEN_S, CachedTokenAuth, Minted, hop_request
from headgate.errors import ClientConfigurationError, ResponseParseError
from headgate.security._credentials import Sender
from headgate.testing import FakeTransport, Respond, TestClock, fake_network, instant_waits
from tests.support.responses import RESPONSE
from tests.support.tokens import TEST_BEARER, premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Iterator

#: The default ``refresh_margin``.
_MARGIN_S = 120.0
#: A lifetime well past the margin, so only the margin decides when the token is due.
_LIFETIME_S = 1200.0
#: Exchanges for one initial mint plus one replacement.
_MINT_AND_RE_MINT = 2
#: Long enough past a mint that a 401 counts as staleness, short enough that the token is still usable.
_PAST_THE_FRESH_WINDOW_S = FRESH_TOKEN_S + 1


#: Guards each counting auth's count: clients on two threads' loops mint at once, and an increment two threads make
#: together can lose one, on a free-threaded build above all. A lock of the module's, so the auth still pickles.
_COUNT = threading.Lock()


class _CountingAuth(CachedTokenAuth):
    """Mint ``tok-1``, ``tok-2``, ... and count exchanges, with no network."""

    def __init__(self, *, lifetime: float = _LIFETIME_S, delay: float = 0.0) -> None:
        """Mint tokens living *lifetime* seconds, each exchange taking *delay* seconds."""
        super().__init__()
        self.mints = 0
        self._lifetime = lifetime
        self._delay = delay

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        if self._delay:
            # Widen the window in which concurrent callers pile up, so a missing lock shows as extra exchanges.
            await asyncio.sleep(self._delay)
        with _COUNT:
            self.mints += 1
            number = self.mints
        yield Minted(f"tok-{number}", self._lifetime)


@pytest.fixture
def clock() -> Iterator[TestClock]:
    """Build every auth in the test on a clock the test drives, through the public timing seam."""
    with TestClock(1000.0).install() as test_clock:
        yield test_clock


type _Factory = Callable[[httpx2.Auth, Callable[[httpx2.Request], httpx2.Response]], httpx2.AsyncClient]


@pytest.fixture
async def client_factory() -> AsyncIterator[_Factory]:
    """Build httpx2 clients over a handler, so the real auth flow runs, and close them afterwards."""
    created: list[httpx2.AsyncClient] = []

    def build(auth: httpx2.Auth, handler: Callable[[httpx2.Request], httpx2.Response]) -> httpx2.AsyncClient:
        client = httpx2.AsyncClient(auth=auth, transport=httpx2.MockTransport(handler), base_url="https://example.test")
        created.append(client)
        return client

    try:
        yield build
    finally:
        for c in created:
            await c.aclose()


def _ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(httpx2.codes.OK, json={"seen": request.headers.get("Authorization")})


def _unauthorized(_request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(httpx2.codes.UNAUTHORIZED)


def _get(url: str = "https://api.example/x") -> httpx2.Request:
    return httpx2.Request("GET", url)


class TestCaching:
    """One exchange serves every request until the token is due."""

    async def test_one_exchange_serves_many_requests(self, client_factory: _Factory) -> None:
        """Reuse the cached token across sequential requests."""
        auth = _CountingAuth()
        client = client_factory(auth, _ok)

        for _ in range(4):
            await client.get("/x")

        assert auth.mints == 1

    async def test_concurrent_first_requests_share_one_exchange(self, client_factory: _Factory) -> None:
        """Serialize the first mint: without the lock each in-flight request fires its own exchange."""
        auth = _CountingAuth(delay=0.01)
        client = client_factory(auth, _ok)

        await asyncio.gather(*(client.get("/x") for _ in range(8)))

        assert auth.mints == 1

    async def test_a_token_inside_the_expiry_margin_is_re_minted(
        self, client_factory: _Factory, clock: TestClock
    ) -> None:
        """Re-mint before expiry: a token that dies mid-flight fails a request that may be an unrepeatable write."""
        auth = _CountingAuth()
        client = client_factory(auth, _ok)
        due_after = _LIFETIME_S - _MARGIN_S

        await client.get("/x")
        clock.advance(due_after - 1)
        await client.get("/x")
        assert auth.mints == 1, "still outside the margin"

        clock.advance(2)
        await client.get("/x")
        assert auth.mints == _MINT_AND_RE_MINT, "inside the margin and before expiry"

    async def test_a_token_is_due_exactly_at_the_margin(self, client_factory: _Factory, clock: TestClock) -> None:
        """Re-mint at the very instant the margin begins, not one tick later."""
        auth = _CountingAuth()
        client = client_factory(auth, _ok)

        await client.get("/x")
        clock.advance(_LIFETIME_S - _MARGIN_S)
        await client.get("/x")

        assert auth.mints == _MINT_AND_RE_MINT

    async def test_a_lifetime_inside_the_refresh_margin_is_reused_until_half_life(
        self, client_factory: _Factory, clock: TestClock
    ) -> None:
        """Refresh a lifetime at or below the margin at half-life, not on every request."""
        lifetime = _MARGIN_S * 0.75
        auth = _CountingAuth(lifetime=lifetime)
        client = client_factory(auth, _ok)

        for _ in range(5):
            await client.get("/x")
        assert auth.mints == 1, "reused, not re-minted per request"

        clock.advance(lifetime / 2 + 1)
        await client.get("/x")
        assert auth.mints == _MINT_AND_RE_MINT, "refreshed at half-life, still before expiry"


@pytest.fixture
def held_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count every token as long-held, so a 401 on it re-mints.

    These tests are about the re-mint itself (a token revoked partway through its lifetime), so they close the
    fresh-token window rather than wait it out. ``TestAFreshTokenIsNotReMinted`` covers the window.
    """
    monkeypatch.setattr(_auth, "FRESH_TOKEN_S", 0.0)


class _FailsAfterFirst(_CountingAuth):
    """Mint ``tok-1``, then fail every later exchange after *delay* seconds, as a token host that went down."""

    def __init__(self, *, delay: float = 0.0) -> None:
        """Fail every exchange after the first, each taking *delay* seconds."""
        super().__init__(delay=delay)
        self.attempts = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.attempts += 1
        if self.attempts > 1:
            if self._delay:
                await asyncio.sleep(self._delay)
            msg = "token host unreachable"
            raise TransportError(msg, source="_FailsAfterFirst")
        async for step in super().mint(request):
            yield step


class _FailsEveryTime(_CountingAuth):
    """Fail every exchange after *delay* seconds, as a token host that is down."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        await asyncio.sleep(self._delay)
        msg = "token host unreachable"
        raise TransportError(msg, source="_FailsEveryTime")
        yield  # unreachable: the yield makes this the async generator a mint is


class _ReadsTheHostsLifetime(_CountingAuth):
    """Mint over a hop, handing ``Minted`` the ``expires_in`` the token host sent: ``None`` where it sent ``null``."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        with _COUNT:
            self.mints += 1
        response = yield httpx2.Request("POST", "https://login.example.test/token")
        await asyncio.sleep(self._delay)
        body = response.json()
        yield Minted(body["access_token"], body.get("expires_in"))


def _token_host(*lifetimes: object) -> Callable[[httpx2.Request], httpx2.Response]:
    """Answer the token hop with *lifetimes* in turn as its ``expires_in``, the last for good; any other call, 200."""
    queued = list(lifetimes)

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path != "/token":
            return _ok(request)
        expires_in = queued.pop(0) if len(queued) > 1 else queued[0]
        return httpx2.Response(httpx2.codes.OK, json={"access_token": "tok-1", "expires_in": expires_in})

    return handle


class TestAFailedMint:
    """A failed mint is shared by the calls that waited for it, and a token still valid outlives a failed refresh."""

    async def test_a_lifetime_the_token_host_sent_as_null_fails_the_waiters_with_one_mint(
        self, client_factory: _Factory
    ) -> None:
        """Share an unreadable lifetime with the calls that waited, as any failed mint: ``null`` is the host's (R1).

        Raised as the mint's own ``TypeError``, it was no failure to share, so each waiter minted again in turn.
        """
        auth = _ReadsTheHostsLifetime(delay=0.01)
        client = client_factory(auth, _token_host(None))

        results = await asyncio.gather(*(client.get("/x") for _ in range(4)), return_exceptions=True)

        assert auth.mints == 1
        assert all(isinstance(result, ResponseParseError) for result in results), results

    async def test_a_refresh_that_reads_no_lifetime_inside_the_margin_keeps_the_valid_token(
        self, client_factory: _Factory, clock: TestClock
    ) -> None:
        """Send the held token when its early refresh reads no lifetime, as when any refresh fails (R1)."""
        auth = _ReadsTheHostsLifetime()
        client = client_factory(auth, _token_host(_LIFETIME_S, None))
        await client.get("/x")

        clock.advance(_LIFETIME_S - 1)
        resp = await client.get("/x")

        assert resp.json() == {"seen": "Bearer tok-1"}
        assert auth.mints == _MINT_AND_RE_MINT, "the refresh was tried"

    async def test_a_failed_refresh_inside_the_margin_keeps_using_the_valid_token(
        self, client_factory: _Factory, clock: TestClock
    ) -> None:
        """Send the held token when its early refresh fails, since it has not expired; raise once it has."""
        auth = _FailsAfterFirst()
        client = client_factory(auth, _ok)
        await client.get("/x")

        clock.advance(_LIFETIME_S - 1)
        resp = await client.get("/x")
        assert resp.json() == {"seen": "Bearer tok-1"}
        assert auth.attempts == _MINT_AND_RE_MINT, "the refresh was tried"

        clock.advance(1)
        with pytest.raises(TransportError):
            await client.get("/x")

    async def test_the_calls_queued_behind_a_failed_refresh_use_the_valid_token_too(
        self, client_factory: _Factory, clock: TestClock
    ) -> None:
        """Send the held token on every call that waited for a refresh that failed, trying the refresh once."""
        auth = _FailsAfterFirst(delay=0.01)
        client = client_factory(auth, _ok)
        await client.get("/x")

        clock.advance(_LIFETIME_S - 1)
        responses = await asyncio.gather(*(client.get("/x") for _ in range(3)))

        assert [resp.json() for resp in responses] == [{"seen": "Bearer tok-1"}] * 3
        assert auth.attempts == _MINT_AND_RE_MINT

    async def test_the_calls_queued_behind_a_failed_mint_share_its_failure(self, client_factory: _Factory) -> None:
        """Fail every call that waited for a mint with that mint's error, instead of each minting again in turn."""
        auth = _FailsEveryTime(delay=0.01)
        client = client_factory(auth, _ok)

        results = await asyncio.gather(*(client.get("/x") for _ in range(4)), return_exceptions=True)

        assert auth.mints == 1
        assert all(isinstance(result, TransportError) for result in results)
        assert len({id(result) for result in results}) == len(results), "each call raises its own copy"

        with pytest.raises(TransportError):
            await client.get("/x")
        assert auth.mints == _MINT_AND_RE_MINT, "a call that starts after the failure mints again"

    @pytest.mark.usefixtures("held_tokens")
    async def test_a_token_a_401_rejected_is_forgotten_when_its_re_mint_fails(self, client_factory: _Factory) -> None:
        """Mint first on the next call, once the re-mint after a 401 failed, rather than send the refused token again.

        The rejected token stayed held, so during a token endpoint's outage every call spent a request and a 401 on it
        before its own re-mint failed.
        """
        seen: list[str | None] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request.headers.get("Authorization"))
            return httpx2.Response(httpx2.codes.UNAUTHORIZED)

        auth = _FailsAfterFirst()
        client = client_factory(auth, handler)
        for _ in range(2):
            with pytest.raises(TransportError):
                await client.get("/x")

        assert seen == ["Bearer tok-1"]
        assert auth.attempts == _MINT_AND_RE_MINT + 1, "the next call minted first"

    async def test_a_token_a_401_rejected_is_forgotten_when_its_re_mint_is_cut_short(self) -> None:
        """Mint first on the next call when the re-mint after a 401 was cut short, as by the deadline, not only failed.

        Only a re-mint that raised a ``ClientError`` dropped the token, so one a hanging token host held past the call's
        deadline, a cancellation, or a hop's network failure left the refused token for the next call to send again.
        """
        auth = premint(_ReadsTheHostsLifetime())
        flow = auth.async_auth_flow(_get())
        rejected = await anext(flow)
        hop = await flow.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=rejected))
        assert hop.url.path == "/token", "the 401 started a re-mint"

        await flow.aclose()  # what httpx2 does when the hop's send is cut off or fails

        assert (await anext(auth.async_auth_flow(_get()))).url.path == "/token", "the next call mints first"


@pytest.mark.usefixtures("held_tokens")
class TestRejection:
    """A 401 on a long-held token re-mints once, never in a loop."""

    async def test_a_401_re_mints_exactly_once(self, client_factory: _Factory) -> None:
        """Re-send the rejected request once, with the replacement token."""
        seen: list[str | None] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request.headers.get("Authorization"))
            return httpx2.Response(httpx2.codes.UNAUTHORIZED if len(seen) == 1 else httpx2.codes.OK)

        auth = _CountingAuth()
        response = await client_factory(auth, handler).get("/x")

        assert response.status_code == httpx2.codes.OK
        assert seen == ["Bearer tok-1", "Bearer tok-2"]

    async def test_a_persistent_401_does_not_loop(self, client_factory: _Factory) -> None:
        """Hand the second 401 to the caller after one re-mint."""
        auth = _CountingAuth()

        response = await client_factory(auth, _unauthorized).get("/x")

        assert response.status_code == httpx2.codes.UNAUTHORIZED
        assert auth.mints == _MINT_AND_RE_MINT

    async def test_concurrent_401s_collapse_to_a_single_re_mint(self, client_factory: _Factory) -> None:
        """Let every waiter reuse the first replacement, because each re-checks against the token it was rejected for.

        A bare "force a re-mint" flag would skip that check and mint once per waiter: five exchanges for four 401s.
        """

        def handler(request: httpx2.Request) -> httpx2.Response:
            rejected = request.headers.get("Authorization", "").endswith("tok-1")
            return httpx2.Response(httpx2.codes.UNAUTHORIZED if rejected else httpx2.codes.OK)

        auth = _CountingAuth(delay=0.01)

        await asyncio.gather(*(client_factory(auth, handler).get("/x") for _ in range(4)))

        assert auth.mints == _MINT_AND_RE_MINT

    async def test_a_streamed_body_survives_the_401_re_send(self) -> None:
        """Buffer a streamed body before the first send, because the 401 path re-sends the request.

        ``requires_request_body = True`` would not do it: httpx2 honors that only in its default flows, which this
        class overrides.
        """
        body = b'{"order": 1}'

        async def stream() -> AsyncIterator[bytes]:
            yield body

        flow = _CountingAuth().async_auth_flow(httpx2.Request("POST", "https://api.example/orders", content=stream()))
        first = await anext(flow)
        second = await flow.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=first))

        assert second.content == body
        assert second.headers["Authorization"] == "Bearer tok-2"


class TestAFreshTokenIsNotReMinted:
    """A 401 on a token minted within ``FRESH_TOKEN_S`` reaches the caller without a re-mint.

    A token that new is not stale, so a replacement carries the same authority and is rejected the same way. Skipping
    the re-mint bounds a gateway that rejects valid tokens to one mint per window instead of one per request.
    """

    async def test_a_gateway_rejecting_fresh_tokens_costs_one_mint_not_one_per_request(
        self, client_factory: _Factory
    ) -> None:
        """Mint once for three rejected requests inside the window."""
        auth = _CountingAuth()
        client = client_factory(auth, _unauthorized)

        responses = [await client.get("/x") for _ in range(3)]

        assert {r.status_code for r in responses} == {httpx2.codes.UNAUTHORIZED}
        assert auth.mints == 1

    @pytest.mark.usefixtures("clock")
    async def test_a_token_held_past_the_window_is_re_minted(self, clock: TestClock) -> None:
        """Re-mint on a 401 once the token has outlived the window."""
        auth = _CountingAuth()
        flow = auth.async_auth_flow(_get())
        first = await anext(flow)
        clock.advance(_PAST_THE_FRESH_WINDOW_S)

        second = await flow.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=first))

        assert second.headers["Authorization"] == "Bearer tok-2"
        assert auth.mints == _MINT_AND_RE_MINT

    async def test_a_token_exactly_as_old_as_the_window_is_re_minted(self, clock: TestClock) -> None:
        """Count a token minted exactly ``FRESH_TOKEN_S`` ago as stale: the window is open at its end."""
        auth = _CountingAuth()
        flow = auth.async_auth_flow(_get())
        first = await anext(flow)
        clock.advance(FRESH_TOKEN_S)

        second = await flow.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=first))

        assert second.headers["Authorization"] == "Bearer tok-2"

    async def test_a_late_401_for_an_already_replaced_token_retries_with_the_replacement(
        self, clock: TestClock
    ) -> None:
        """Judge freshness on the token rejected, not on the cache: a replaced one is worth a mint-free retry."""
        auth = _CountingAuth()
        a = auth.async_auth_flow(_get("https://api.example/a"))
        b = auth.async_auth_flow(_get("https://api.example/b"))
        sent_a = await anext(a)
        sent_b = await anext(b)  # both on tok-1
        clock.advance(_PAST_THE_FRESH_WINDOW_S)

        retried_a = await a.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=sent_a))  # mints tok-2, now fresh
        retried_b = await b.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=sent_b))  # rejected the old tok-1

        assert retried_a.headers["Authorization"] == retried_b.headers["Authorization"] == "Bearer tok-2"
        assert auth.mints == _MINT_AND_RE_MINT

    async def test_a_401_to_a_request_sent_without_the_token_rejects_nothing(self) -> None:
        """Keep the token when the credential guard withheld it: the 401 judged an unsigned request, not the token."""
        auth = premint(_CountingAuth())
        flow = auth.async_auth_flow(_get("https://cdn.example/x"))
        sent = await anext(flow)
        del sent.headers["Authorization"]  # as the guard does for an origin the client does not trust

        with pytest.raises(StopAsyncIteration):
            await flow.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=sent))

        assert auth.mints == 0

    async def test_an_untrusted_origins_401_neither_mints_nor_re_sends(self) -> None:
        """Send an unsigned call to another origin once, and keep the token, when that origin answers 401."""
        sent: list[httpx2.Request] = []

        def answer(request: httpx2.Request) -> httpx2.Response:
            sent.append(request)
            return httpx2.Response(httpx2.codes.UNAUTHORIZED)

        auth = premint(_CountingAuth())
        client = Client(
            base_url="https://api.example",
            auth=auth,
            http=HttpOptions(transport=httpx2.MockTransport(answer)),
        )
        async with client:
            with pytest.raises(AuthError):
                await client.get("https://cdn.example/x", expect=RESPONSE)

        assert [("Authorization" in request.headers) for request in sent] == [False]
        assert auth.mints == 0


class TestSeed:
    """``seed`` caches a token obtained elsewhere."""

    async def test_a_seeded_token_is_used_without_minting(self, client_factory: _Factory) -> None:
        """Stamp the seeded token, and never exchange for one."""
        auth = premint(_CountingAuth())

        response = await client_factory(auth, _ok).get("/x")

        assert response.json()["seen"] == f"Bearer {TEST_BEARER}"
        assert auth.mints == 0

    async def test_a_seeded_token_counts_as_long_held(self) -> None:
        """Re-mint on a 401, because a seeded token's age is unknown and so it is never fresh."""
        auth = premint(_CountingAuth())
        flow = auth.async_auth_flow(_get())
        first = await anext(flow)

        second = await flow.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=first))

        assert second.headers["Authorization"] == "Bearer tok-1"
        assert auth.mints == 1

    async def test_a_seeded_lifetime_is_counted_from_the_seed(self, client_factory: _Factory, clock: TestClock) -> None:
        """Re-mint once the seeded token's remaining lifetime enters the margin."""
        auth = _CountingAuth()
        auth.seed(Minted("restored", _LIFETIME_S))
        client = client_factory(auth, _ok)

        clock.advance(_LIFETIME_S - _MARGIN_S - 1)
        assert (await client.get("/x")).json()["seen"] == "Bearer restored"
        clock.advance(2)
        assert (await client.get("/x")).json()["seen"] == "Bearer tok-1"


class TestPrecedence:
    """A caller's own credential wins."""

    async def test_an_explicit_authorization_header_wins(self, client_factory: _Factory) -> None:
        """Skip the flow entirely for a caller's ``Authorization``: no mint, and the caller's header is sent."""
        auth = _CountingAuth()

        response = await client_factory(auth, _ok).get("/x", headers={"Authorization": "Bearer caller"})

        assert auth.mints == 0
        assert response.json()["seen"] == "Bearer caller"


class TestRotationRefusal:
    """``reject_credential_rotation`` fails fast on a rotated long-lived credential."""

    def test_a_changed_credential_is_refused_by_name(self) -> None:
        """Name the rotation and the setting to fix in the error."""
        with pytest.raises(ClientConfigurationError, match="rotating") as exc:
            _CountingAuth().reject_credential_rotation("new-token", "configured-token", setting="EXAMPLE_REFRESH_TOKEN")

        assert "EXAMPLE_REFRESH_TOKEN" in str(exc.value)
        assert exc.value.source == "_CountingAuth"
        assert str(exc.value).startswith("[_CountingAuth] _CountingAuth's token endpoint returned a new long-lived")
        assert "new-token" not in str(exc.value)

    @pytest.mark.parametrize("returned", [None, "", "same"], ids=["absent", "empty", "echoed"])
    def test_an_absent_or_echoed_credential_is_benign(self, returned: str | None) -> None:
        """Accept a missing, empty or echoed credential: only a different one means rotation."""
        _CountingAuth().reject_credential_rotation(returned, "same", setting="EXAMPLE_REFRESH_TOKEN")

    @pytest.mark.parametrize(
        ("returned", "configured", "kinds"),
        [
            (b"same", "same", "bytes against str"),
            ("same", b"same", "str against bytes"),
            (None, 7, "NoneType against int"),
        ],
        ids=["bytes-returned", "bytes-configured", "int-configured"],
    )
    def test_credentials_of_two_kinds_are_refused_naming_both(
        self, returned: object, configured: object, kinds: str
    ) -> None:
        """Refuse a credential that is no ``str`` with a ``TypeError`` naming both, rather than read it as rotated.

        ``b"same"`` never equals ``"same"``, so a token endpoint's bytes read as a new credential, the wrong refusal.
        """
        message = rf"^returned= and configured= take the two credentials as str, to compare them \(got {kinds}\)"
        with pytest.raises(TypeError, match=message):
            _CountingAuth().reject_credential_rotation(
                cast("Any", returned), cast("Any", configured), setting="EXAMPLE_REFRESH_TOKEN"
            )


class _HoppingAuth(CachedTokenAuth[tuple[str, str]]):
    """Mint through requests the flow yields (a cookie-plus-crumb exchange) and ride as a header pair."""

    credential_headers = frozenset({"X-Cookie", "X-Crumb"})

    def __init__(self) -> None:
        """Start with no mints counted."""
        super().__init__()
        self.mints = 0

    @override
    async def mint(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request | Minted[tuple[str, str]], httpx2.Response]:
        self.mints += 1
        seed = yield httpx2.Request("GET", "https://seed.test/seed")
        second = yield httpx2.Request("GET", "https://seed.test/token", headers={"X-Seed": seed.headers["x-cookie"]})
        yield Minted((seed.headers["x-cookie"], second.text), math.inf)

    @override
    def attach(self, request: httpx2.Request, token: tuple[str, str]) -> None:
        request.headers["X-Cookie"], request.headers["X-Crumb"] = token

    @override
    def skips(self, request: httpx2.Request) -> bool:
        return request.url.path.startswith("/open")


def _crumb_server(seen: list[str]) -> Callable[[httpx2.Request], httpx2.Response]:
    """Serve the cookie-plus-crumb exchange and echo the pair a data request carries, recording every request."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(f"{request.url.host}{request.url.path}")
        if request.url.path == "/seed":
            return httpx2.Response(httpx2.codes.OK, headers={"x-cookie": "c1"})
        if request.url.path == "/token":
            return httpx2.Response(httpx2.codes.OK, text="crumb-1")
        return httpx2.Response(
            httpx2.codes.OK, json={"cookie": request.headers.get("x-cookie"), "crumb": request.headers.get("x-crumb")}
        )

    return handle


class TestAMintThatYieldsRequests:
    """``mint``: the exchange's requests are sent by the client's own stack, under the same cache and lock."""

    async def test_the_hops_go_through_the_client_and_the_pair_is_attached(self, client_factory: _Factory) -> None:
        """Send each hop through the client, then attach the minted pair to the call."""
        seen: list[str] = []

        resp = await client_factory(_HoppingAuth(), _crumb_server(seen)).get("/data")

        assert resp.json() == {"cookie": "c1", "crumb": "crumb-1"}
        assert seen == ["seed.test/seed", "seed.test/token", "example.test/data"]

    async def test_every_hop_is_marked_as_an_auth_hop(self, client_factory: _Factory) -> None:
        """Mark each yielded request with ``AUTH_HOP``, whether or not the subclass did, and not the call itself."""
        marks: dict[str, bool] = {}
        serve = _crumb_server([])

        def handle(request: httpx2.Request) -> httpx2.Response:
            marks[request.url.path] = bool(request.extensions.get(AUTH_HOP))
            return serve(request)

        await client_factory(_HoppingAuth(), handle).get("/data")

        assert marks == {"/seed": True, "/token": True, "/data": False}

    async def test_a_failed_hop_is_recognized_as_an_auth_hop_failure(self, client_factory: _Factory) -> None:
        """Let the breaker see a hop's failure as the credential host's, even for a hop the subclass left unmarked."""

        def handle(request: httpx2.Request) -> httpx2.Response:
            msg = "down"
            raise httpx2.ConnectError(msg, request=request)

        with pytest.raises(httpx2.ConnectError) as exc:
            await client_factory(_HoppingAuth(), handle).get("/data")

        assert hop_request(exc.value) is not None

    async def test_the_pair_is_cached_and_concurrent_first_calls_share_one_mint(self, client_factory: _Factory) -> None:
        """Hold the lock across the hops, so concurrent first calls wait for one mint and reuse it."""
        seen: list[str] = []
        auth = _HoppingAuth()
        client = client_factory(auth, _crumb_server(seen))

        await asyncio.gather(*(client.get("/data") for _ in range(4)))
        await client.get("/data")

        assert auth.mints == 1
        assert seen.count("seed.test/seed") == 1

    async def test_a_skipped_request_neither_mints_nor_carries_the_pair(self, client_factory: _Factory) -> None:
        """Send a request the auth skips as it is, without minting."""
        seen: list[str] = []
        auth = _HoppingAuth()

        resp = await client_factory(auth, _crumb_server(seen)).get("/open/x")

        assert resp.json() == {"cookie": None, "crumb": None}
        assert auth.mints == 0
        assert seen == ["example.test/open/x"]

    async def test_a_failure_while_minting_leaves_no_token_and_the_next_request_mints_again(
        self, client_factory: _Factory
    ) -> None:
        """Release the lock and cache nothing when a hop fails, so the next request starts a fresh mint."""
        auth = _HoppingAuth()
        failing = True
        serve = _crumb_server([])

        def handle(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/seed" and failing:
                msg = "down"
                raise httpx2.ConnectError(msg, request=request)
            return serve(request)

        client = client_factory(auth, handle)
        with pytest.raises(httpx2.ConnectError):
            await client.get("/data")
        failing = False
        resp = await client.get("/data")

        assert resp.json() == {"cookie": "c1", "crumb": "crumb-1"}
        assert auth.mints == _MINT_AND_RE_MINT

    async def test_cancelling_a_call_mid_hop_releases_the_lock(self) -> None:
        """Release the lock when the flow is closed while a hop is in flight, so the next request can mint."""
        auth = _HoppingAuth()
        abandoned = auth.async_auth_flow(_get())
        await anext(abandoned)  # the seed hop, sent with the lock held

        await abandoned.aclose()  # what httpx2 does when the hop raises or the caller is cancelled
        retried = auth.async_auth_flow(_get())

        assert (await anext(retried)).url.path == "/seed"

    async def test_a_flow_that_never_yields_minted_is_a_clear_error(self) -> None:
        """Name the subclass when its mint flow ends without a credential."""

        class _Unfinished(CachedTokenAuth):
            """Mint through a flow that yields nothing."""

            @override
            async def mint(
                self, request: httpx2.Request
            ) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
                if request.url.path == "/never":
                    yield Minted("unreachable", 1.0)

        with pytest.raises(RuntimeError, match=r"_Unfinished\.mint ended without yielding Minted"):
            await anext(_Unfinished().async_auth_flow(_get()))


class TestASubclassMustSupplyAMint:
    """A subclass supplies ``mint``, or inherits one."""

    async def test_an_override_inherited_from_a_parent_counts(self) -> None:
        """Accept a subclass of a provider's auth, which supplies no mint of its own."""

        class _Child(_CountingAuth):
            """Inherit the parent's mint."""

        sent = await anext(_Child().async_auth_flow(_get()))

        assert sent.headers["Authorization"] == "Bearer tok-1"


class TestHopRequest:
    """``hop_request`` finds the marked request a request error or a status error was raised for, and no other."""

    def test_an_error_on_a_marked_request_is_an_own_requests(self) -> None:
        """Find a request error's request, and a status error's, when it carries the marker."""
        hop = httpx2.Request("GET", "https://seed.test/", extensions={AUTH_HOP: Sender.MINT})
        refused = httpx2.HTTPStatusError("refused", request=hop, response=httpx2.Response(401, request=hop))

        assert hop_request(httpx2.ConnectError("down", request=hop)) is hop
        assert hop_request(refused) is hop

    def test_an_error_on_the_calls_own_request_is_not(self) -> None:
        """Charge an unmarked request's failure to its host."""
        assert hop_request(httpx2.ConnectError("down", request=_get())) is None

    def test_an_error_built_without_a_request_is_not(self) -> None:
        """Treat a request error with no request attached, as a transport double may raise, as the call's own."""
        assert hop_request(httpx2.ConnectError("down")) is None

    def test_an_error_that_is_not_a_request_error_is_not(self) -> None:
        """Ignore exceptions httpx2 does not stamp with a request, such as a bare ``OSError``."""
        assert hop_request(OSError("reset")) is None


class TestOneMint:
    """``mint`` is the one hook: an async generator ending with ``Minted``, whether or not it makes a request."""

    async def test_a_mint_with_no_hop_yields_only_minted(self, client_factory: _Factory) -> None:
        """Cache the token a mint yields without sending any request of its own (P15, E7)."""

        class _Vendor(CachedTokenAuth):
            @override
            async def mint(
                self, request: httpx2.Request
            ) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
                yield Minted("vendor-token", 3600.0)

        response = await client_factory(_Vendor(), _ok).get("/x")

        assert response.json() == {"seen": "Bearer vendor-token"}

    def test_an_auth_without_a_mint_cannot_be_built(self) -> None:
        """Leave ``mint`` abstract, so a subclass without one fails when built, naming it."""

        class _NoMint(CachedTokenAuth):
            """Supply no mint."""

        with pytest.raises(TypeError, match="abstract method 'mint'"):
            cast("Any", _NoMint)()

    async def test_seed_takes_a_minted(self, client_factory: _Factory) -> None:
        """Cache a token obtained elsewhere in the shape a mint ends with (P15)."""
        auth = _CountingAuth()
        auth.seed(Minted("restored", 3600.0))

        response = await client_factory(auth, _ok).get("/x")

        assert (response.json(), auth.mints) == ({"seen": "Bearer restored"}, 0)

    async def test_a_mint_reaches_the_fake_network(self) -> None:
        """Send the exchange through the client's stack, so ``fake_network`` answers it (F2's probe)."""

        class _Flow(CachedTokenAuth):
            @override
            async def mint(
                self, request: httpx2.Request
            ) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
                response = yield httpx2.Request("POST", "https://login.tasks.example/token", data={"id": "x"})
                yield Minted(response.json()["access_token"], 3600.0)

        fake = (
            FakeTransport()
            .reply("POST", "/token", Respond(json={"access_token": "tok"}))
            .reply("GET", "/v2/me", Respond(json={"ok": True}))
        )
        with fake_network(fake), instant_waits():
            client = Client(base_url="https://api.tasks.example/v2", auth=_Flow())
        async with client:
            await client.get("me", expect=RESPONSE)

        assert [str(call.url) for call in fake.calls] == [
            "https://login.tasks.example/token",
            "https://api.tasks.example/v2/me",
        ]


class TestNoBaseConstructor:
    """The base keeps its state itself, made on first use, so a subclass need not call ``super().__init__()``."""

    async def test_a_subclass_that_skips_super_init_works(self, client_factory: _Factory) -> None:
        """Mint and cache for a subclass whose constructor never calls the base's (E14's ``NoSuper``)."""

        class _NoSuper(CachedTokenAuth):
            def __init__(self, secret: str) -> None:
                self._secret = secret  # no super().__init__()

            @override
            async def mint(
                self, request: httpx2.Request
            ) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
                yield Minted(f"for-{self._secret}", 3600.0)

        auth = _NoSuper("s")
        client = client_factory(auth, _ok)
        first, second = await client.get("/x"), await client.get("/x")

        assert first.json() == second.json() == {"seen": "Bearer for-s"}
        assert auth.credential_identity() == auth.credential_identity()

    async def test_refresh_margin_is_a_class_attribute(self, client_factory: _Factory, clock: TestClock) -> None:
        """Re-mint ``refresh_margin`` seconds before expiry, as the subclass sets it."""

        class _ShortMargin(_CountingAuth):
            refresh_margin = 10.0

        auth = _ShortMargin()
        client = client_factory(auth, _ok)
        await client.get("/x")
        clock.advance(_LIFETIME_S - 11)
        await client.get("/x")
        assert auth.mints == 1, "outside a 10-second margin"

        clock.advance(1)
        await client.get("/x")
        assert auth.mints == _MINT_AND_RE_MINT

    @pytest.mark.parametrize(
        ("margin", "error", "got"),
        [(-1.0, ValueError, "-1.0"), (math.nan, ValueError, "nan"), (True, TypeError, "bool"), ("5", TypeError, "str")],
        ids=["negative", "nan", "bool", "str"],
    )
    def test_a_refresh_margin_that_is_not_seconds_is_refused(
        self, margin: object, error: type[Exception], got: str
    ) -> None:
        """Refuse, when the class is defined, a margin that is not a number (``TypeError``), or negative or NaN."""
        wanted = "the seconds before expiry to refresh, a finite number of 0 or more"
        message = rf"^_Bad\.refresh_margin takes {wanted} \(got {got}\)$"
        with pytest.raises(error, match=message):
            type("_Bad", (_CountingAuth,), {"refresh_margin": margin})

    async def test_the_token_runs_on_the_timing_the_client_is_built_under(self) -> None:
        """Keep the test clock for an auth given to a client inside ``install()``, though the calls come after it."""
        clock = TestClock(1000.0)
        with clock.install():
            auth = _CountingAuth()
            client = Client(
                base_url="https://api.example", auth=auth, http=HttpOptions(transport=httpx2.MockTransport(_ok))
            )
        async with client:
            await client.get("x", expect=RESPONSE)
            clock.advance(_LIFETIME_S - _MARGIN_S)
            await client.get("x", expect=RESPONSE)

        assert auth.mints == _MINT_AND_RE_MINT


async def _coroutine_mint(_self: object, _request: httpx2.Request) -> Minted[str]:
    """Mint with ``return``, not ``yield``."""
    return Minted("tok", 3600.0)


def _generator_mint(_self: object, _request: httpx2.Request) -> Iterator[Minted[str]]:
    """Mint as a sync generator."""
    yield Minted("tok", 3600.0)


def _plain_mint(_self: object, _request: httpx2.Request) -> None:
    """Mint as a plain function, which yields nothing."""


async def _async_generator_mint(_self: object, _request: httpx2.Request) -> AsyncIterator[Minted[str]]:
    """Mint as an async generator, as the flow drives it."""
    yield Minted("tok", 3600.0)


def _awaiting[**P, R](mint: Callable[P, R]) -> Callable[P, Coroutine[Any, Any, R]]:
    """Wrap *mint* in an ``async def`` that returns what it returns, as a decorator for coroutines does."""

    @functools.wraps(mint)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        return mint(*args, **kwargs)

    return wrapper


@pytest.mark.parametrize(
    ("mint", "kind"),
    [
        (_coroutine_mint, "coroutine function"),
        (_generator_mint, "generator function"),
        (_plain_mint, "plain function"),
        (_awaiting(_async_generator_mint), "coroutine function"),
    ],
    ids=["coroutine", "sync-generator", "plain", "coroutine-wrapping-an-async-generator"],
)
def test_a_mint_that_is_not_an_async_generator_is_refused_when_defined(mint: object, kind: str) -> None:
    """Refuse a mint the flow cannot drive (R1), showing the spelling to write; it died at the first call."""
    refusal = rf"_Wrong\.mint is a {kind}: write async def mint\(self, request\): \.\.\. yield Minted"
    with pytest.raises(TypeError, match=refusal):
        type("_Wrong", (CachedTokenAuth,), {"mint": mint})


@pytest.mark.parametrize("hook", ["skips", "attach"])
def test_an_async_token_hook_is_refused_when_defined(hook: str) -> None:
    """Refuse a coroutine-function ``skips`` or ``attach`` (R2): a coroutine is truthy, and is never awaited."""

    async def coroutine(*_args: object) -> None:
        """Stand in for an ``async def`` hook."""

    with pytest.raises(TypeError, match=rf"_Async\.{hook} is a coroutine function, which CachedTokenAuth calls"):
        type("_Async", (_CountingAuth,), {hook: coroutine, "credential_headers": frozenset({"x-token"})})


@pytest.mark.parametrize(
    ("lifetime", "error", "got"),
    [
        (0.0, ValueError, "0.0"),
        (-5.0, ValueError, "-5.0"),
        (math.nan, ValueError, "nan"),
        (True, TypeError, "bool"),
        ("60", TypeError, "str"),
    ],
    ids=["zero", "negative", "nan", "bool", "str"],
)
def test_a_minted_lifetime_that_is_not_positive_seconds_is_refused(
    lifetime: object, error: type[Exception], got: str
) -> None:
    """Refuse, when it is built, a lifetime that is not a number (``TypeError``), or not above 0 (R9)."""
    message = rf"^Minted\(lifetime=\) takes the seconds the token lives, a number above 0 \(got {got}\)$"
    with pytest.raises(error, match=message):
        Minted("tok", cast("float", lifetime))


def test_a_minted_lifetime_may_be_infinite() -> None:
    """Accept ``math.inf``, a token that never expires, as a test's pre-minted bearer is."""
    assert Minted("tok", math.inf).lifetime == math.inf


@pytest.mark.parametrize("token", ["", "   ", "\t"], ids=["empty", "blank", "tab"])
def test_a_minted_token_is_not_empty(token: str) -> None:
    """Refuse an empty or blank token, a token endpoint's empty ``access_token``, which would send ``Bearer `` alone."""
    message = r"^Minted takes a token that is not empty or blank: is the value it was read from set\?$"
    with pytest.raises(ValueError, match=message):
        Minted(token, 60.0)


def test_a_minted_token_of_another_type_is_left_to_attach() -> None:
    """Take a token that is not a ``str`` as it is, empty or not: the ``attach`` that sends it judges it."""
    assert Minted(b"", 60.0).token == b""


def test_an_infinite_refresh_margin_is_refused() -> None:
    """Refuse ``math.inf``: a margin is a finite number of seconds (R9)."""
    with pytest.raises(ValueError, match=r"_Bad\.refresh_margin takes the seconds before expiry .*\(got inf\)$"):
        type("_Bad", (_CountingAuth,), {"refresh_margin": math.inf})


#: What the refusal of an instance's own ``refresh_margin`` says after its class's name.
_INSTANCE_MARGIN = (
    r"\.refresh_margin is read from the class, so a margin an instance sets would never be read: set it on the class, "
    r"as refresh_margin: ClassVar = 30\.0, or refresh_margin = 30\.0 in the class body$"
)


async def test_an_instance_margin_does_not_skip_the_check(client_factory: _Factory) -> None:
    """Refuse a margin written into the instance, which the cache would never read, as the call caches a token (R9)."""
    auth = _CountingAuth()
    vars(auth)["refresh_margin"] = -100.0

    with pytest.raises(TypeError, match=rf"^_CountingAuth{_INSTANCE_MARGIN}"):
        await client_factory(auth, _ok).get("/x")


class _MarginPerInstance(_CountingAuth):
    """Set ``refresh_margin`` on the instance, in ``__init__``, where the cache never read it."""

    def __init__(self, margin: float) -> None:
        """Set *margin* on the instance, untyped: ty reports the assignment to a ``ClassVar`` on a typed one."""
        super().__init__()
        cast("Any", self).refresh_margin = margin


def test_a_refresh_margin_set_on_an_instance_is_refused_where_it_is_read() -> None:
    """Refuse a margin an instance sets, as a token is cached, saying to set it on the class, which the cache reads.

    It was taken, and ignored.
    """
    auth = _MarginPerInstance(10.0)

    with pytest.raises(TypeError, match=rf"^_MarginPerInstance{_INSTANCE_MARGIN}"):
        auth.seed(Minted("seeded", _LIFETIME_S))


def test_a_refresh_margin_given_to_the_class_later_is_checked_where_it_is_read() -> None:
    """Check the class's margin as a token is cached, as when it was defined, so a margin assigned later is (R6)."""

    class _Reassigned(_CountingAuth):
        """A token auth whose margin is assigned after its class was defined."""

    _Reassigned.refresh_margin = -5.0

    refusal = r"^_Reassigned\.refresh_margin takes the seconds before expiry .*\(got -5\.0\)$"
    with pytest.raises(ValueError, match=refusal):
        _Reassigned().seed(Minted("seeded", _LIFETIME_S))


async def test_a_margin_an_instance_set_is_refused_at_each_call_before_a_token_is_minted(
    client_factory: _Factory,
) -> None:
    """Refuse the call before minting: each call asked the token endpoint for a token, then failed caching it (R2b)."""
    auth = _MarginPerInstance(10.0)
    client = client_factory(auth, _ok)

    for _ in range(2):
        with pytest.raises(TypeError, match=rf"^_MarginPerInstance{_INSTANCE_MARGIN}"):
            await client.get("/x")
    assert auth.mints == 0


async def test_a_margin_given_to_the_class_later_is_refused_at_the_call_before_a_token_is_minted(
    client_factory: _Factory,
) -> None:
    """Check the class's margin as each call starts, so one assigned after the class was defined mints nothing."""

    class _Reassigned(_CountingAuth):
        """A token auth whose margin is assigned after its class was defined."""

    _Reassigned.refresh_margin = -5.0
    auth = _Reassigned()

    refusal = r"^_Reassigned\.refresh_margin takes the seconds before expiry .*\(got -5\.0\)$"
    with pytest.raises(ValueError, match=refusal):
        await client_factory(auth, _ok).get("/x")
    assert auth.mints == 0


def _client_for(auth: CachedTokenAuth) -> Client:
    """Build a client for *auth* over a transport that answers 200."""
    return Client(base_url="https://api.example", auth=auth, http=HttpOptions(transport=httpx2.MockTransport(_ok)))


class TestOneTiming:
    """A token auth runs on one timing: its clients' (R6). A second timing is refused once the first was used."""

    def test_clients_on_two_timings_are_refused(self) -> None:
        """Refuse a second client built on another timing than the first one's."""
        auth = _CountingAuth()
        with TestClock().install():
            _client_for(auth)
        with pytest.raises(TypeError, match=r"_CountingAuth already runs its token lifetimes on another timing"):
            _client_for(auth)

    def test_a_token_seeded_on_another_timing_is_refused(self) -> None:
        """Refuse a client on a test clock for an auth seeded before the block, and say to seed inside it."""
        auth = _CountingAuth()
        auth.seed(Minted("seeded", 600.0))
        with TestClock().install(), pytest.raises(TypeError, match=r"seed it inside the same block"):
            _client_for(auth)

    async def test_clients_and_a_seed_under_one_timing_are_accepted(self) -> None:
        """Accept a seed and two clients in one block, all on its clock."""
        clock = TestClock(1000.0)
        with clock.install():
            auth = _CountingAuth()
            auth.seed(Minted("seeded", _LIFETIME_S))
            first, second = _client_for(auth), _client_for(auth)
        async with first, second:
            await first.get("x", expect=RESPONSE)
            clock.advance(_LIFETIME_S)
            await second.get("x", expect=RESPONSE)

        assert auth.mints == 1

    async def test_an_auth_touched_before_any_client_takes_the_clients_timing(self) -> None:
        """Rebind an auth that holds no token and minted none to the timing of the client it is given."""
        clock = TestClock(1000.0)
        auth = _CountingAuth()
        auth.credential_identity()  # makes its state on the system timing
        with clock.install():
            client = _client_for(auth)
        async with client:
            await client.get("x", expect=RESPONSE)
            clock.advance(_LIFETIME_S - _MARGIN_S)
            await client.get("x", expect=RESPONSE)

        assert auth.mints == _MINT_AND_RE_MINT


async def test_a_copy_keeps_a_cache_of_its_own(client_factory: _Factory) -> None:
    """Give ``copy.copy(auth)`` its own token cache, lock and identity, not the original's."""
    auth = _CountingAuth()
    await client_factory(auth, _ok).get("/x")
    duplicate = copy.copy(auth)
    await client_factory(duplicate, _ok).get("/x")
    await client_factory(auth, _ok).get("/x")

    assert (auth.mints, duplicate.mints) == (1, 2)
    assert duplicate.credential_identity() != auth.credential_identity()


@pytest.mark.parametrize("called", [False, True], ids=["before-a-call", "after-a-call"])
async def test_an_auth_a_client_holds_copies_and_pickles_without_its_token(*, called: bool) -> None:
    """Copy, deep-copy and pickle an auth a client holds, each copy with a cache of its own, the pickle with no token.

    The token state holds each event loop's mints, which no copy shares and no pickle can hold. ``copy.deepcopy``
    replays the reduce protocol as ``pickle.loads`` would.
    """
    auth = _CountingAuth()
    async with _client_for(auth) as client:
        if called:
            await client.get("x", expect=RESPONSE)
        pickled = pickle.dumps(auth)
        copies = [copy.copy(auth), copy.deepcopy(auth)]

    assert b"tok-1" not in pickled
    for duplicate in copies:
        assert duplicate.credential_identity() != auth.credential_identity()
        assert duplicate.mints == auth.mints


def test_a_client_refused_for_its_timing_builds_no_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse a client on a second timing before it builds an ``httpx2.AsyncClient``, and leave the auth's clock."""
    built: list[object] = []

    class _Counting(httpx2.AsyncClient):
        def __init__(self, **kwargs: object) -> None:
            built.append(self)
            super().__init__(**cast("Any", kwargs))

    auth = _CountingAuth()
    first_clock = TestClock()
    with first_clock.install():
        _client_for(auth)
    monkeypatch.setattr(httpx2, "AsyncClient", _Counting)
    with pytest.raises(TypeError, match=r"already runs its token lifetimes on another timing"):
        _client_for(auth)

    assert built == []
    with first_clock.install():
        _client_for(auth)  # still on the first client's timing


#: A lifetime so short that every call finds the token due, so each mints, and concurrent calls wait on the lock.
_ALWAYS_DUE_S = 1e-6


async def _three_calls_at_once(auth: CachedTokenAuth) -> None:
    """Make three concurrent calls with *auth* on a client of the running event loop, each minting in turn."""
    async with _client_for(auth) as client:
        await asyncio.gather(*(client.get("x", expect=RESPONSE) for _ in range(3)))


class TestEventLoops:
    """One auth serves clients on several event loops: its mint lock is the running loop's, not the first loop's."""

    def test_clients_on_two_loops_in_turn_share_one_auth(self) -> None:
        """Mint under a second loop's own lock, where one bound to the first loop raised ``RuntimeError``."""
        auth = _CountingAuth(lifetime=_ALWAYS_DUE_S, delay=0.001)
        asyncio.run(_three_calls_at_once(auth))
        asyncio.run(_three_calls_at_once(auth))

        assert auth.mints == 2 * 3

    def test_clients_on_two_threads_share_one_auth(self) -> None:
        """Mint on two threads' loops at once, each waiting on the lock of its own loop."""
        auth = _CountingAuth(lifetime=_ALWAYS_DUE_S, delay=0.001)
        with ThreadPoolExecutor(max_workers=2) as threads:
            runs = [threads.submit(asyncio.run, _three_calls_at_once(auth)) for _ in range(2)]
        for run in runs:
            run.result()  # re-raises what the thread's loop raised

        assert auth.mints == 2 * 3
