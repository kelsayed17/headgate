# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``CassetteFilter`` with the real vcrpy: what a recorded cassette holds, and that it replays.

vcrpy patches httpx2's own transports (``AsyncHTTPTransport`` and ``MockTransport``), below headgate's stack, so the
network here is an ``httpx2.MockTransport`` and every send that reaches it is recorded, except the ones the filter
skips. The filter's vcrpy configuration alone does it all, as an SDK's tests set it up, since they cannot add
middleware to the client the SDK builds; as the client's middleware too, it does the same.

A ``CachedTokenAuth``'s mint, whatever it sends, is never recorded, since its auth can be seeded when replaying. An
auth's own token exchange is recorded without its body, and its answer with every secret-named field as ``***``, so a
client whose auth makes one replays without the network, and no secret is written down.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest
import vcr

from headgate import Auth, CachedTokenAuth, CallPolicy, Client, HttpOptions, Minted, Rate, as_bytes
from headgate.testing import CassetteFilter
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from pathlib import Path

_BASE = "https://api.example.test"
_MINT_URL = "https://auth.example.test/token"

#: The secrets the exchange involves: the long-lived key the mint sends, the token it returns, the session cookie.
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


class _ExchangingAuth(Auth):
    """An auth of one's own whose flow makes its own token exchange, from the API key in its body, as the mint does."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return _API_KEY.encode()

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield httpx2.Request("POST", _MINT_URL, json={"api_key": _API_KEY})
        await response.aread()
        request.headers["Authorization"] = f"Bearer {response.json()['token']}"
        yield request


class _Rebuilds(Auth):
    """An auth of one's own whose flow sends a copy of the call's request it built, without the call's extensions."""

    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"static-value"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        headers = {**request.headers, "Authorization": "Bearer static-value"}
        yield httpx2.Request(request.method, request.url, headers=headers, content=request.content)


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
    ("auth", "exchange_recorded"),
    [
        pytest.param(_MintingAuth, False, id="mint"),
        pytest.param(lambda: _VendorMint(_network), False, id="vendor-sdk-mint"),
        pytest.param(_ExchangingAuth, True, id="own-exchange"),
    ],
)
async def test_a_cassette_holds_the_call_and_no_credential(
    tmp_path: Path, auth: Callable[[], Auth], *, exchange_recorded: bool, middleware: bool
) -> None:
    """Record the call itself; keep the bearer, the key, the token and the cookie out of the file.

    A mint is left out whatever it sends: one that called through a client of its own, a vendor SDK's, was recorded
    with the key in its body, as the configuration alone recorded every mint. An auth's own exchange is recorded, as
    its auth has nothing to seed, with no body and the token as ``***``.
    """
    recorded = await _record(tmp_path / "call.yaml", auth(), middleware=middleware)

    assert f"{_BASE}/data" in recorded
    assert _BODY.decode() in recorded
    assert (_MINT_URL in recorded) is exchange_recorded
    for secret in (_API_KEY, _MINTED, _SESSION):
        assert secret not in recorded


async def test_a_flows_rebuild_of_the_calls_request_is_recorded_as_the_call(tmp_path: Path) -> None:
    """Record a request a flow built in the call's place, without the call's extensions, as the call it is.

    It was taken for the flow's own token exchange and left out of the cassette.
    """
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


@pytest.mark.parametrize("replaying", [False, True])
async def test_an_auths_own_exchange_replays_without_the_network(tmp_path: Path, *, replaying: bool) -> None:
    """Replay an auth's own token exchange from the cassette, then the call, though no secret was recorded.

    The exchange was left out of the cassette, so a replay sent it, the key in its body, to the real network; and a
    replaying filter refused it, saying to seed an auth that has nothing to seed.
    """
    cassette = tmp_path / "call.yaml"
    await _record(cassette, _ExchangingAuth())

    filtered = CassetteFilter(auths=(_ExchangingAuth(),), replaying=replaying)
    with vcr.VCR(**filtered.vcr_config()).use_cassette(str(cassette), record_mode="none"):
        client = _client(_ExchangingAuth(), filtered, httpx2.MockTransport(_refuse), middleware=False)
        assert await client.get("data", expect=as_bytes) == _BODY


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
