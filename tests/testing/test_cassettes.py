# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``CassetteFilter`` with the real vcrpy: what a recorded cassette holds, and that it replays.

vcrpy patches httpx2's own transports (``AsyncHTTPTransport`` and ``MockTransport``), below headgate's stack, so the
network here is an ``httpx2.MockTransport`` and every send that reaches it is recorded, except the ones the filter
skips. The filter's vcrpy configuration alone does it all, as an SDK's tests set it up, since they cannot add
middleware to the client the SDK builds; as the client's middleware too, it does the same.

A ``CachedTokenAuth``'s mint, whatever it sends, is never recorded, since its auth can be seeded when replaying, and
neither is what an auth flow's own code sends. A request a flow marks as its own fails a recording and a replay
alike: a cassette holds the API's calls, made under an auth that sends none.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest
import vcr

from headgate import (
    Auth,
    BearerAuth,
    CachedTokenAuth,
    CallPolicy,
    Client,
    HttpOptions,
    Minted,
    Rate,
    as_bytes,
)
from headgate.testing import CassetteFilter, RecordedRequest
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from pathlib import Path

_BASE = "https://api.example.test"
_MINT_ORIGIN = "https://auth.example.test"
_MINT_URL = f"{_MINT_ORIGIN}/token"

#: The secrets the token exchange involves: the long-lived key the mint sends, the token it returns, the session cookie.
_API_KEY = "long-lived-api-key"
_MINTED = "minted-access-value"
_SESSION = "session-cookie-value"

#: The body the endpoint answers with.
_BODY = b"the endpoint's answer"


class _MintingAuth(CachedTokenAuth):
    """A bearer minted through the client's own stack, from an API key sent in the mint's body."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        del request
        response = yield httpx2.Request("POST", _MINT_URL, json={"api_key": _API_KEY})
        yield Minted(response.json()["token"], 3600.0)


class _VendorMint(CachedTokenAuth):
    """A bearer minted through a client of the mint's own, as a vendor SDK's call does: it yields only the Minted."""

    def __init__(self, network: Callable[[httpx2.Request], httpx2.Response]) -> None:
        """Mint over *network*."""
        self._network = network

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        del request
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(self._network)) as own:
            response = await own.post(_MINT_URL, json={"api_key": _API_KEY})
        yield Minted(response.json()["token"], 3600.0)


class _Own(Auth):
    """An auth of one's own that sets ``Authorization``; each subclass writes its flow."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return _API_KEY.encode()


class _ExchangingAuth(_Own):
    """An auth of one's own whose flow makes its own token exchange, from the API key in its body, as the mint does."""

    own_request_origins: ClassVar = frozenset({_MINT_ORIGIN})

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield self.own_request(httpx2.Request("POST", _MINT_URL, json={"api_key": _API_KEY}))
        request.headers["Authorization"] = f"Bearer {response.json()['token']}"
        yield request


class _LogsIn(_Own):
    """An auth of one's own that logs in to the call's own URL with a password, as a JSON-RPC API takes it."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        login = {"method": "user.login", "params": {"password": _API_KEY}}
        response = yield self.own_request(httpx2.Request("POST", request.url, json=login))
        request.headers["Authorization"] = f"Bearer {response.json()['token']}"
        yield request


class _VendorInTheFlow(_Own):
    """An auth of one's own whose flow gets its token from a vendor library, which sends through a client of its own."""

    def __init__(self, network: Callable[[httpx2.Request], httpx2.Response]) -> None:
        """Have the vendor send over *network*."""
        self._network = network

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(self._network)) as vendor:
            response = await vendor.post(_MINT_URL, json={"api_key": _API_KEY})
        request.headers["Authorization"] = f"Bearer {response.json()['token']}"
        yield request


class _Rebuilds(_Own):
    """An auth of one's own whose flow sends a copy of the call's request it built, with the call's extensions."""

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        headers = {**request.headers, "Authorization": "Bearer static-value"}
        extensions = request.extensions
        yield httpx2.Request(
            request.method, request.url, headers=headers, content=request.content, extensions=extensions
        )


def _network(request: httpx2.Request) -> httpx2.Response:
    """Answer the mint with a token, and the endpoint with its body and a session cookie."""
    if request.url == _MINT_URL:
        return httpx2.Response(200, json={"token": _MINTED, "expires_in": 3600})
    return httpx2.Response(200, content=_BODY, headers={"Set-Cookie": f"session={_SESSION}"})


def _refuse(request: httpx2.Request) -> httpx2.Response:
    """Fail the test if a replayed call reaches the network."""
    msg = f"{request.method} {request.url} reached the network during replay"
    raise AssertionError(msg)


def _client(auth: Auth, cassettes: CassetteFilter, network: httpx2.MockTransport, *, middleware: bool = True) -> Client:
    """Build a client signing with *auth* over *network*, with *cassettes* as its middleware unless not *middleware*."""
    return Client(
        base_url=_BASE,
        policy=CallPolicy(rate=Rate.per_second(1000)),
        auth=auth,
        http=HttpOptions(transport=network),
        middleware=(cassettes,) if middleware else (),
    )


#: The filter's two set-ups: its vcrpy configuration alone, and as the client's middleware too.
_SET_UPS = pytest.mark.parametrize("middleware", [False, True], ids=["vcr-config-alone", "as-middleware"])


async def _record(path: Path, auth: Auth, *, middleware: bool = False) -> str:
    """Record one call through *auth* into the cassette at *path*, and return the cassette's text."""
    cassettes = CassetteFilter(auths=(auth,))
    with vcr.VCR(**cassettes.vcr_config()).use_cassette(str(path), record_mode="all"):
        client = _client(auth, cassettes, httpx2.MockTransport(_network), middleware=middleware)
        assert await client.get("data", expect=as_bytes) == _BODY
    return await asyncio.to_thread(path.read_text, encoding="utf-8")


@_SET_UPS
@pytest.mark.parametrize(
    "auth", [pytest.param(_MintingAuth, id="mint"), pytest.param(lambda: _VendorMint(_network), id="vendor-sdk-mint")]
)
async def test_a_cassette_holds_the_call_and_no_credential(
    tmp_path: Path, auth: Callable[[], Auth], *, middleware: bool
) -> None:
    """Record the call itself, not the mint; keep the bearer, the key, the token and the cookie out of the file.

    The configuration alone recorded the mint, its body holding the key and its response the token, and either set-up
    recorded a mint that called through a client of its own, a vendor SDK's.
    """
    recorded = await _record(tmp_path / "call.yaml", auth(), middleware=middleware)

    assert f"{_BASE}/data" in recorded
    assert _BODY.decode() in recorded
    for secret in (_API_KEY, _MINTED, _SESSION, _MINT_URL):
        assert secret not in recorded


async def test_a_flows_rebuild_of_the_calls_request_is_recorded_as_the_call(tmp_path: Path) -> None:
    """Record a request a flow built in the call's place, with the call's extensions, as the call it is."""
    recorded = await _record(tmp_path / "call.yaml", _Rebuilds())

    assert f"{_BASE}/data" in recorded
    assert "static-value" not in recorded


async def test_a_cassette_replays_without_the_network(tmp_path: Path) -> None:
    """Replay the recorded answer to a client whose auth is seeded, as the recipe says, never touching the network."""
    cassettes = CassetteFilter(auths=(_MintingAuth(),))
    cassette = tmp_path / "call.yaml"
    recorder = vcr.VCR(**cassettes.vcr_config())
    with recorder.use_cassette(str(cassette), record_mode="all"):
        await _client(_MintingAuth(), cassettes, httpx2.MockTransport(_network)).get("data", expect=as_bytes)

    with recorder.use_cassette(str(cassette), record_mode="none"):
        replayed = await _client(premint(_MintingAuth()), cassettes, httpx2.MockTransport(_refuse)).get(
            "data", expect=as_bytes
        )

    assert replayed == _BODY


@_SET_UPS
@pytest.mark.parametrize("replaying", [False, True], ids=["recording", "replaying"])
@pytest.mark.parametrize("auth", [_ExchangingAuth, _LogsIn], ids=["a-token-exchange", "a-login-to-the-calls-url"])
async def test_an_own_request_fails_a_recording_and_a_replay(
    tmp_path: Path, auth: Callable[[], Auth], *, replaying: bool, middleware: bool
) -> None:
    """Refuse an own request under a cassette before vcrpy sends it on, recording or replaying, naming the recipe.

    It was recorded as it was sent, its secret in its body and the token in its answer; left out of the cassette, a
    replay would send it to the network. No replay can serve it, so a cassette is made under an auth that sends none.
    """
    cassette = tmp_path / "call.yaml"
    filtered = CassetteFilter(auths=(auth(),), replaying=replaying)
    sent: list[httpx2.Request] = []
    with vcr.VCR(**filtered.vcr_config()).use_cassette(str(cassette), record_mode="none" if replaying else "all"):
        network = httpx2.MockTransport(lambda request: sent.append(request) or _network(request))
        client = _client(auth(), filtered, network, middleware=middleware)
        with pytest.raises(AssertionError, match=r"an auth flow's own request .* is never recorded.*BearerAuth"):
            await client.get("data", expect=as_bytes)

    assert sent == []
    recorded = await asyncio.to_thread(cassette.read_text, encoding="utf-8") if cassette.exists() else ""
    assert _API_KEY not in recorded
    assert _MINTED not in recorded


async def test_a_flows_own_code_is_left_out_of_the_cassette(tmp_path: Path) -> None:
    """Leave out what a vendor library sends from inside a flow, as a mint's vendor request, and record the call after.

    It was recorded, the key in its body and the token in its answer. A replaying filter refuses it, as it refuses a
    mint it sees, before vcrpy sends it on.
    """
    cassette = tmp_path / "call.yaml"
    recorded = await _record(cassette, _VendorInTheFlow(_network))

    assert f"{_BASE}/data" in recorded
    for secret in (_API_KEY, _MINTED, _MINT_URL):
        assert secret not in recorded

    replaying = CassetteFilter(auths=(_VendorInTheFlow(_refuse),), replaying=True)
    with vcr.VCR(**replaying.vcr_config()).use_cassette(str(cassette), record_mode="none"):
        client = _client(_VendorInTheFlow(_refuse), replaying, httpx2.MockTransport(_refuse), middleware=False)
        with pytest.raises(AssertionError, match=r"an auth flow's own code .* is never recorded"):
            await client.get("data", expect=as_bytes)


class _Recorded:
    """The part of a vcrpy request the filter reads: its URI."""

    def __init__(self, uri: str) -> None:
        """Stand for a request to *uri*."""
        self.uri = uri


async def test_the_mark_ends_with_the_own_request() -> None:
    """Mark an own request for a recorder's hooks while it is sent, and not the call's request after it.

    A recorder of the test's own asks the filter's hook about each send as vcrpy does: the call goes on recorded.
    """
    hook = CassetteFilter().before_record_request
    seen: list[tuple[str, str]] = []

    def network(request: httpx2.Request) -> httpx2.Response:
        recorded: RecordedRequest = _Recorded(str(request.url))
        try:
            outcome = "recorded" if hook(recorded) is not None else "left out"
        except AssertionError:
            outcome = "refused"
        seen.append((str(request.url), outcome))
        return _network(request)

    client = _client(_ExchangingAuth(), CassetteFilter(), httpx2.MockTransport(network), middleware=False)
    async with client:
        await client.get("data", expect=as_bytes)

    assert seen == [(_MINT_URL, "refused"), (f"{_BASE}/data", "recorded")]


async def test_a_replay_under_an_auth_that_sends_no_own_request(tmp_path: Path) -> None:
    """Record under a bearer held beforehand, and replay under any, as the testing guide's recipe does.

    The flow that sends its own request fails the recording, naming the recipe; the bearer makes the cassette, which
    replays.
    """
    cassette = tmp_path / "call.yaml"
    with pytest.raises(AssertionError, match=r"BearerAuth"):
        await _record(cassette, _ExchangingAuth())

    recorder = vcr.VCR(**CassetteFilter(auths=(BearerAuth("obtained-beforehand"),), replaying=True).vcr_config())
    with recorder.use_cassette(str(cassette), record_mode="all"):
        live = _client(
            BearerAuth("obtained-beforehand"), CassetteFilter(), httpx2.MockTransport(_network), middleware=False
        )
        assert await live.get("data", expect=as_bytes) == _BODY
    with recorder.use_cassette(str(cassette), record_mode="none"):
        replay = _client(BearerAuth("test-token"), CassetteFilter(), httpx2.MockTransport(_refuse), middleware=False)
        assert await replay.get("data", expect=as_bytes) == _BODY
    assert "obtained-beforehand" not in await asyncio.to_thread(cassette.read_text, encoding="utf-8")


@_SET_UPS
@pytest.mark.parametrize(
    "auth",
    [pytest.param(_MintingAuth, id="mint"), pytest.param(lambda: _VendorMint(_refuse), id="vendor-sdk-mint")],
)
async def test_an_unseeded_mint_is_refused_when_replaying(
    tmp_path: Path, auth: Callable[[], Auth], *, middleware: bool
) -> None:
    """Refuse a mint a replaying filter sees, instead of letting it reach the network with the auth's secret.

    Only the middleware refused it, and only a hop the mint yielded: the configuration alone, which tells a mint by the
    client's mark, refuses it too, before vcrpy would send it on, whatever sends it.
    """
    cassette = tmp_path / "call.yaml"
    await _record(cassette, _MintingAuth())

    replaying = CassetteFilter(auths=(_MintingAuth(),), replaying=True)
    sent: list[httpx2.Request] = []
    with vcr.VCR(**replaying.vcr_config()).use_cassette(str(cassette), record_mode="none"):
        client = _client(
            auth(),
            replaying,
            httpx2.MockTransport(lambda request: sent.append(request) or _network(request)),
            middleware=middleware,
        )
        with pytest.raises(AssertionError, match=r"seed the auth"):
            await client.get("data", expect=as_bytes)
    assert sent == []


async def test_a_replay_under_once_of_a_recorded_cassette_refuses_an_unseeded_mint(tmp_path: Path) -> None:
    """Refuse an unseeded mint under ``record_mode="once"`` over a recorded cassette, which vcrpy replays (a guard).

    A filter built with ``replaying=False`` there leaves the mint out as when recording, and vcrpy sends it on to the
    network, the secret with it, so the guide's recipe builds the filter with ``replaying=True`` whenever vcrpy replays.
    """
    cassette = tmp_path / "call.yaml"
    await _record(cassette, _MintingAuth())
    for replaying in (False, True):
        sent: list[httpx2.Request] = []
        filtered = CassetteFilter(auths=(_MintingAuth(),), replaying=replaying)
        network = httpx2.MockTransport(lambda request, sent=sent: sent.append(request) or _network(request))
        with vcr.VCR(**filtered.vcr_config()).use_cassette(str(cassette), record_mode="once"):
            client = _client(_MintingAuth(), filtered, network, middleware=False)
            if replaying:
                with pytest.raises(AssertionError, match=r"seed the auth"):
                    await client.get("data", expect=as_bytes)
            else:
                assert await client.get("data", expect=as_bytes) == _BODY
        assert [str(request.url) for request in sent] == ([] if replaying else [_MINT_URL])


class _MintsByQuery(CachedTokenAuth):
    """A mint whose hop carries its key in the query, under a name no secret-name list holds."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        del request
        response = yield httpx2.Request("GET", _MINT_URL, params={"client_key": _API_KEY})
        yield Minted(response.json()["token"], 3600.0)


async def test_a_refused_mint_is_named_with_every_query_value_redacted() -> None:
    """Name an unseeded mint's hop in a replay's refusal with every query value redacted: no name is declared."""
    replaying = CassetteFilter(auths=(_MintsByQuery(),), replaying=True)
    client = _client(_MintsByQuery(), replaying, httpx2.MockTransport(_refuse))
    with pytest.raises(AssertionError, match=r"\(https://auth\.example\.test/token\?client_key=\*\*\*\)") as raised:
        await client.get("data", expect=as_bytes)
    assert _API_KEY not in str(raised.value)
