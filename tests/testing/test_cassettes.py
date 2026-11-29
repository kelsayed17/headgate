# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``CassetteFilter`` with the real vcrpy: what a recorded cassette holds, and that it replays.

vcrpy patches httpx2's own transports (``AsyncHTTPTransport`` and ``MockTransport``), below headgate's stack, so the
network here is an ``httpx2.MockTransport`` and every send that reaches it is recorded, except the ones the filter
skips. The filter's vcrpy configuration alone keeps an auth flow's hops out, as an SDK's tests set it up, since they
cannot add middleware to the client the SDK builds; as the client's middleware too, it does the same.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, override

import httpx2
import pytest
import vcr

from headgate import Auth, CachedTokenAuth, CallPolicy, Client, HttpOptions, Minted, Rate, as_bytes
from headgate.testing import CassetteFilter
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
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


def _network(request: httpx2.Request) -> httpx2.Response:
    """Answer the mint with a token, and the endpoint with its body and a session cookie."""
    if request.url == _MINT_URL:
        return httpx2.Response(200, json={"token": _MINTED})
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


@_SET_UPS
@pytest.mark.parametrize("auth", [_MintingAuth, _ExchangingAuth], ids=["mint", "own-exchange"])
async def test_a_cassette_holds_the_call_and_no_credential(
    tmp_path: Path, auth: type[Auth], *, middleware: bool
) -> None:
    """Record the call itself, not the mint; keep the bearer, the key, the token and the cookie out of the file.

    The configuration alone recorded the mint, its body holding the key and its response the token, and so did an
    auth's own token exchange either way.
    """
    cassettes = CassetteFilter(auths=(auth(),))
    cassette = tmp_path / "call.yaml"

    with vcr.VCR(**cassettes.vcr_config()).use_cassette(str(cassette), record_mode="all"):
        client = _client(auth(), cassettes, httpx2.MockTransport(_network), middleware=middleware)
        body = await client.get("data", expect=as_bytes)

    recorded = cassette.read_text(encoding="utf-8")
    assert body == _BODY
    assert f"{_BASE}/data" in recorded
    assert _BODY.decode() in recorded
    for secret in (_API_KEY, _MINTED, _SESSION, _MINT_URL):
        assert secret not in recorded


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
async def test_an_unseeded_mint_is_refused_when_replaying(tmp_path: Path, *, middleware: bool) -> None:
    """Refuse a mint a replaying filter sees, instead of letting it reach the network with the auth's secret.

    Only the middleware refused it as a mint; the configuration alone, which tells a hop by the client's mark, refuses
    it too, before vcrpy would send the hop it skips on to the network.
    """
    recording = CassetteFilter(auths=(_MintingAuth(),))
    cassette = tmp_path / "call.yaml"
    with vcr.VCR(**recording.vcr_config()).use_cassette(str(cassette), record_mode="all"):
        await _client(_MintingAuth(), recording, httpx2.MockTransport(_network)).get("data", expect=as_bytes)

    replaying = CassetteFilter(auths=(_MintingAuth(),), replaying=True)
    sent: list[httpx2.Request] = []
    with vcr.VCR(**replaying.vcr_config()).use_cassette(str(cassette), record_mode="none"):
        client = _client(
            _MintingAuth(),
            replaying,
            httpx2.MockTransport(lambda request: sent.append(request) or _network(request)),
            middleware=middleware,
        )
        with pytest.raises(AssertionError, match=r"seed the auth"):
            await client.get("data", expect=as_bytes)
    assert sent == []
