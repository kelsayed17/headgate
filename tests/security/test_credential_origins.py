# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Credentials reach only ``base_url``'s origin and ``trusted_origins``, on every hop; the requests still go out.

Each auth headgate ships declares what it stamps, and the credential guard withholds exactly that from any other
origin: on the first request (an absolute URL), on a redirect, and on a redirect an auth flow's own hop is answered
with. ``Authorization``, ``Proxy-Authorization`` and (without a cookie jar) ``Cookie`` are withheld whatever the auth.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, LiteralString, override

import httpx2
import pytest

from headgate import (
    Auth,
    CachedTokenAuth,
    CallPolicy,
    Client,
    HttpOptions,
    Minted,
    QueryParamAuth,
    Raw,
    SecurityOptions,
    StaticHeaderAuth,
)
from headgate._core import CredentialStamper
from headgate.errors import ForbiddenDestinationError
from headgate.msgspec import reader
from headgate.pagination import LinkHeader
from headgate.security._credentials import CHAIN_ORIGIN, CredentialGuard
from headgate.testing import FakeTransport
from tests.security._web import BASE, Web
from tests.support.responses import RESPONSE
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from headgate import Next


class _Bearer(CachedTokenAuth):
    """A bearer auth whose exchange never runs: tests seed it."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        raise NotImplementedError
        yield  # unreachable: the yield makes this the async generator a mint is


class _HeaderToken(CachedTokenAuth):
    """A token riding its own header, declared in ``credential_headers``."""

    credential_headers: ClassVar = frozenset({"X-Token"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        raise NotImplementedError
        yield  # unreachable: the yield makes this the async generator a mint is

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        request.headers["X-Token"] = token


class _QueryToken(CachedTokenAuth):
    """A token riding the query, as a provider taking ``?access_token=`` wants, declared in ``credential_params``."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset({"access_token"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        raise NotImplementedError
        yield  # unreachable: the yield makes this the async generator a mint is

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        request.url = request.url.copy_set_param("access_token", token)


def _auths() -> list[Auth]:
    """Return one of each auth, ready to stamp without a network exchange."""
    return [
        StaticHeaderAuth({"X-Api-Key": "k"}),
        QueryParamAuth({"api_key": "k"}),
        premint(_Bearer()),
        premint(_HeaderToken()),
        premint(_QueryToken()),
    ]


_AUTH_IDS = ["static-header", "query-param", "bearer", "custom-header-token", "query-token"]


def _carries(request: httpx2.Request, auth: Auth) -> set[str]:
    """Return which of the credentials *auth* declares *request* carries."""
    assert isinstance(auth, CredentialStamper)
    headers = {name for name in auth.credential_headers if name in request.headers}
    return headers | {name for name in auth.credential_params if name in request.url.params}


#: Query credentials the server echoes into a redirect's ``Location``, as an open redirect that copies the query does.
_ECHOED_KEY = "?api_key=k&access_token=t"


@pytest.mark.parametrize("auth", _auths(), ids=_AUTH_IDS)
@pytest.mark.parametrize(
    ("base_url", "target"),
    [
        (BASE, "https://files.example/signed"),
        (BASE, "https://api.example:8443/x"),
        ("http://api.example", "https://api.example/x"),
    ],
    ids=["other-host", "other-port", "other-scheme"],
)
async def test_a_redirect_off_the_origin_is_followed_without_the_credential(
    auth: Auth, base_url: str, target: str
) -> None:
    """Withhold every stamped credential from a hop to another host, port or scheme, and still follow it.

    httpx2 keeps ``Authorization`` on an upgrade from ``http`` to ``https`` on the same host; the guard does not, since
    the upgraded origin is not the client's.
    """
    web = Web({f"{base_url}/start": target + _ECHOED_KEY})
    async with web.client(auth=auth, base_url=base_url) as client:
        resp = await client.get("start", expect=RESPONSE)

    first, hop = web.sent
    assert resp.text == "ok"
    assert _carries(first, auth)
    assert _carries(hop, auth) == set()


@pytest.mark.parametrize("auth", _auths(), ids=_AUTH_IDS)
async def test_a_same_origin_redirect_keeps_the_credential(auth: Auth) -> None:
    """Keep the credential on a hop that stays on the client's origin, an explicit default port included."""
    web = Web({f"{BASE}/start": "https://api.example:443/other" + _ECHOED_KEY})
    async with web.client(auth=auth) as client:
        await client.get("start", expect=RESPONSE)

    assert all(_carries(request, auth) for request in web.sent)


@pytest.mark.parametrize("auth", _auths(), ids=_AUTH_IDS)
async def test_a_trusted_origin_keeps_the_credential(auth: Auth) -> None:
    """Send the credential to an origin listed in ``trusted_origins``, given in any normalisable form."""
    web = Web()
    trusted = HttpOptions(security=SecurityOptions(trusted_origins=frozenset({"HTTPS://FILES.example:443"})))
    async with web.client(auth=auth, http=trusted) as client:
        await client.get("https://files.example/signed", expect=RESPONSE)

    assert _carries(web.sent[0], auth)


async def test_a_trusted_origin_keeps_a_redirected_credential() -> None:
    """Keep a stamped header on a redirect to a trusted origin (httpx2 drops ``Authorization`` there by itself)."""
    web = Web({f"{BASE}/start": "https://files.example/signed"})
    trusted = HttpOptions(security=SecurityOptions(trusted_origins=frozenset({"https://files.example"})))
    async with web.client(auth=StaticHeaderAuth({"X-Api-Key": "k"}), http=trusted) as client:
        await client.get("start", expect=RESPONSE)

    assert web.sent[1].headers["X-Api-Key"] == "k"


@pytest.mark.parametrize("auth", _auths(), ids=_AUTH_IDS)
async def test_an_absolute_foreign_url_is_sent_unsigned(auth: Auth) -> None:
    """Send a call to an absolute URL on another origin (a cursor URL) without the credential."""
    web = Web()
    async with web.client(auth=auth) as client:
        resp = await client.get("https://cdn.example/page?cursor=2", expect=RESPONSE)

    (sent,) = web.sent
    assert resp.text == "ok"
    assert _carries(sent, auth) == set()
    assert sent.url.params["cursor"] == "2"


async def test_only_the_stamped_query_parameter_is_removed() -> None:
    """Keep the call's own parameters, its URL's and its ``params=``, when the auth's is removed from a foreign URL."""
    web = Web()
    async with web.client(auth=QueryParamAuth({"api_key": "k"})) as client:
        await client.get("https://cdn.example/page?cursor=2", expect=RESPONSE, params={"series": "Y"})

    assert web.sent[0].url.params.multi_items() == [("cursor", "2"), ("series", "Y")]


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("https://cdn.example/page?api_key=mine&cursor=%FA%01&flag", b"/page?cursor=%FA%01&flag"),
        ("https://cdn.example/page?api%5Fkey=mine&q=1", b"/page?q=1"),
        ("https://cdn.example/page?cursor=%FA%01&flag", b"/page?cursor=%FA%01&flag"),
        ("https://cdn.example/page", b"/page"),
    ],
    ids=["the-urls-own-key", "an-encoded-spelling", "the-auths-own-stamp", "the-whole-query"],
)
async def test_the_stamped_parameter_leaves_the_rest_of_the_query_as_written(url: LiteralString, sent: bytes) -> None:
    """Take the auth's parameter off a foreign URL, whatever its spelling, and send every other byte as written."""
    web = Web()
    async with web.client(auth=QueryParamAuth({"api_key": "k"})) as client:
        await client.get(url, expect=RESPONSE)

    assert web.sent[0].url.raw_path == sent


@pytest.mark.parametrize("name", ["Authorization", "Proxy-Authorization", "Cookie"])
async def test_a_credential_header_of_any_origin_is_withheld_whatever_the_auth(name: str) -> None:
    """Withhold the well-known credential headers from a foreign first request, whatever names the auth declares."""
    web = Web()
    async with web.client(auth=StaticHeaderAuth({"X-Api-Key": "k"})) as client:
        await client.get("https://cdn.example/x", expect=RESPONSE, headers={name: "secret"})
        await client.get("x", expect=RESPONSE, headers={name: "secret"})

    foreign, home = web.sent
    assert name not in foreign.headers
    assert name in home.headers


async def test_a_default_header_credential_is_withheld_from_a_foreign_origin() -> None:
    """Withhold an ``Authorization`` configured in ``HttpOptions.headers`` from another origin."""
    web = Web()
    async with web.client(http=HttpOptions(headers={"Authorization": "Bearer configured"})) as client:
        await client.get("https://cdn.example/x", expect=RESPONSE)

    assert "Authorization" not in web.sent[0].headers


async def test_a_body_keeps_its_content_type_on_a_foreign_origin() -> None:
    """Send ``Content-Type`` to any origin, client-wide or a view's: it names the body, never a caller."""
    web = Web()
    http = HttpOptions(headers={"Content-Type": "application/json"})
    async with web.client(http=http) as client:
        await client.post("https://cdn.example/x", body=Raw(b"{}"), expect=RESPONSE)
        await client.with_options(headers={"Content-Type": "text/csv"}).post(
            "https://cdn.example/x", body=Raw(b"a,b"), expect=RESPONSE
        )

    assert [request.headers.get("content-type") for request in web.sent] == ["application/json", "text/csv"]


def _cookie_client(sent: list[httpx2.Request], headers: dict[str, str] | None = None) -> Client:
    """Return a client with a cookie jar and *headers*, over a web where ``/login`` on any origin sets a cookie for it.

    Each request is recorded in *sent*.
    """

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if request.url.path == "/login":
            return httpx2.Response(httpx2.codes.OK, headers={"Set-Cookie": f"sid={request.url.host}"}, text="ok")
        return httpx2.Response(httpx2.codes.OK, text="ok")

    http = HttpOptions(cookies=True, headers=headers or {}, transport=httpx2.MockTransport(answer))
    return Client(base_url=BASE, policy=CallPolicy(retry=None), http=http)


async def test_a_cookie_jar_sends_each_origin_its_own_cookies() -> None:
    """Leave ``Cookie`` to the jar on a client that keeps one: another origin gets the cookies it set, and no others."""
    sent: list[httpx2.Request] = []
    async with _cookie_client(sent) as client:
        await client.get("login", expect=RESPONSE)
        await client.get("https://cdn.example/login", expect=RESPONSE)
        await client.get("https://cdn.example/x", expect=RESPONSE)
        await client.get("x", expect=RESPONSE)

    assert [request.headers.get("Cookie") for request in sent[2:]] == ["sid=cdn.example", "sid=api.example"]


@pytest.mark.parametrize("where", ["client", "call"])
async def test_an_explicit_cookie_stays_off_a_foreign_origin_beside_a_jar(where: str) -> None:
    """Withhold a ``Cookie`` set in ``headers=`` from another origin, jar or not: the jar did not scope it."""
    sent: list[httpx2.Request] = []
    explicit = {"Cookie": "sid=secret"}
    on_call = explicit if where == "call" else {}
    async with _cookie_client(sent, explicit if where == "client" else None) as client:
        await client.get("https://cdn.example/login", expect=RESPONSE, headers=on_call)
        await client.get("https://cdn.example/x", expect=RESPONSE, headers=on_call)
        await client.get("x", expect=RESPONSE, headers=on_call)

    assert [request.headers.get("Cookie") for request in sent] == [None, "sid=cdn.example", "sid=secret"]


class _MintingAuth(CachedTokenAuth):
    """Mint by posting a basic-auth request, a secret header and a form body to a token host on another origin."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        response = yield httpx2.Request(
            "POST",
            "https://login.example/token",
            headers={"Authorization": "Basic Y2xpZW50OnNlY3JldA==", "X-Client-Secret": "s3cret"},
            data={"client_secret": "s3cret"},
        )
        yield Minted(response.text, 3600.0)


@pytest.mark.parametrize(
    ("redirects", "keeps"),
    [
        ({}, [True]),
        ({"https://login.example/token": "https://login.example/v2/token"}, [True, True]),
    ],
    ids=["direct", "same-origin-redirect"],
)
async def test_a_mint_hop_carries_its_credential_to_the_origin_it_named(
    redirects: dict[str, str], keeps: list[bool]
) -> None:
    """Let a mint hop carry its credential to its own token host, on a redirect within it too."""
    web = Web(redirects)
    async with web.client(auth=_MintingAuth()) as client:
        await client.get("data", expect=RESPONSE)

    *mint_hops, call = web.sent
    assert ["Authorization" in hop.headers for hop in mint_hops] == keeps
    assert call.headers["Authorization"] == "Bearer ok"
    assert all(hop.extensions[CHAIN_ORIGIN] == "https://login.example" for hop in mint_hops)


@pytest.mark.parametrize(
    "target",
    ["https://evil.example/steal", "https://api.example/token", "https://login.example:8443/token"],
    ids=["foreign", "base-origin", "other-port"],
)
async def test_a_mint_hops_redirect_off_its_origin_is_refused(target: str) -> None:
    """Refuse a mint hop's redirect to any other origin: its header and body credentials would go with it."""
    web = Web({"https://login.example/token": target})
    async with web.client(auth=_MintingAuth()) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"refused to follow a token mint's redirect"):
            await client.get("data", expect=RESPONSE)

    assert [str(request.url) for request in web.sent] == ["https://login.example/token"]


class _ExchangingAuth(Auth):
    """An auth of one's own whose flow sends a client secret, in two headers and the form, to a token host first.

    The host is the flow's to choose, and may be one the server named (a 401's ``Bearer realm``), never vetted.
    """

    credential_headers: ClassVar = frozenset({"authorization", "x-client-secret"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"s3cret"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield httpx2.Request(
            "POST",
            "https://login.example/token",
            headers={"Authorization": "Basic Y2xpZW50OnNlY3JldA==", "X-Client-Secret": "s3cret"},
            data={"client_secret": "s3cret"},
        )
        request.headers["Authorization"] = f"Bearer {(await response.aread()).decode()}"
        yield request


@pytest.mark.parametrize(
    ("trusted", "carried"),
    [(frozenset[str](), False), (frozenset({"https://login.example"}), True)],
    ids=["untrusted", "trusted"],
)
async def test_an_auths_own_exchange_carries_its_credentials_only_to_a_trusted_origin(
    trusted: frozenset[str], *, carried: bool
) -> None:
    """Withhold the credentials from an auth's own exchange to an origin you do not trust, as from any request.

    The exchange was trusted at whatever origin it named, so a token host the server named got the Basic credentials.
    """
    web = Web()
    http = HttpOptions(security=SecurityOptions(trusted_origins=trusted))
    async with web.client(auth=_ExchangingAuth(), http=http) as client:
        await client.get("data", expect=RESPONSE)

    exchange, call = web.sent
    assert [name in exchange.headers for name in ("Authorization", "X-Client-Secret")] == [carried] * 2
    assert CHAIN_ORIGIN not in exchange.extensions
    assert call.headers["Authorization"] == "Bearer ok"


@pytest.mark.parametrize("trusted", [frozenset[str](), frozenset({"https://login.example"})], ids=["host", "trusted"])
@pytest.mark.parametrize(
    "target",
    ["https://evil.example/steal", "https://api.example/token"],
    ids=["foreign", "base-origin"],
)
async def test_an_auths_own_exchanges_redirect_off_its_origin_is_refused(target: str, trusted: frozenset[str]) -> None:
    """Refuse an auth's own exchange's redirect to another origin, as a mint hop's, the token host trusted or not.

    A 307 re-sent the exchange's form, the client secret in it, to whatever origin the token host named.
    """
    redirect = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": target})
    fake = FakeTransport().reply("POST", "https://login.example/token", redirect).reply("POST", target, 200)
    http = HttpOptions(transport=fake, security=SecurityOptions(trusted_origins=trusted))
    async with Client(base_url=BASE, auth=_ExchangingAuth(), http=http) as client:
        with pytest.raises(ForbiddenDestinationError, match=r"follow the redirect of an auth flow's own request"):
            await client.get("data", expect=RESPONSE)

    assert [str(call.url) for call in fake.calls] == ["https://login.example/token"]


class _Rebuilds(Auth):
    """An auth of one's own whose flow sends a copy of the call's request it built, with its key added.

    It builds the copy without the call's extensions, as the auth guide allowed.
    """

    credential_headers: ClassVar = frozenset({"x-api-key"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"k"

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        yield httpx2.Request(request.method, request.url, headers={**request.headers, "X-Api-Key": "k"})


async def test_a_flows_rebuild_of_the_calls_request_is_sent_as_the_call() -> None:
    """Send a request a flow built in the call's place as the call, though it lacks the call's extensions.

    It was taken for the flow's own token exchange: trusted at the origin it named, so a call naming another origin's
    URL carried the key and the client-wide header there, and held to it, so a redirect to a CDN was refused.
    """
    web = Web({f"{BASE}/download": "https://cdn.example/blob"})
    http = HttpOptions(headers={"X-Tenant": "acme"})
    async with web.client(auth=_Rebuilds(), http=http) as client:
        await client.get("https://files.example/report", expect=RESPONSE)
        await client.get("download", expect=RESPONSE)

    elsewhere, download, cdn = web.sent
    assert [("X-Api-Key" in hop.headers, "X-Tenant" in hop.headers) for hop in web.sent] == [
        (False, False),
        (True, True),
        (False, False),
    ]
    assert [str(hop.url) for hop in (elsewhere, download, cdn)] == [
        "https://files.example/report",
        f"{BASE}/download",
        "https://cdn.example/blob",
    ]
    assert all(hop.extensions.get("timeout") for hop in web.sent), "each went out with the call's timeouts"


@pytest.mark.parametrize("marker", [None, 1, "https://other.example"], ids=["absent", "not-text", "other-origin"])
def test_a_chain_marker_trusts_only_its_own_origin(marker: object) -> None:
    """Trust a request off the trusted origins only when its chain marker names exactly its origin."""
    guard = CredentialGuard(auth=None, base_url=httpx2.URL(BASE), http=HttpOptions(), cookie_jar=None)
    extensions = {} if marker is None else {CHAIN_ORIGIN: marker}
    request = httpx2.Request("GET", "https://login.example/x", extensions=extensions)

    assert not guard.trusts(request)
    assert guard.trusts(
        httpx2.Request("GET", "https://login.example/x", extensions={CHAIN_ORIGIN: "https://login.example"})
    )


class _Signer:
    """A signing middleware that signs every attempt, wherever it goes, and declares what it stamps."""

    credential_headers: ClassVar = frozenset({"X-Signature"})
    credential_params: ClassVar = frozenset({"sig"})

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Stamp a signature header and query parameter, then send."""
        request.headers["X-Signature"] = "signed"
        request.url = request.url.copy_merge_params({"sig": "s"})
        return await call_next(request)


def _signed(request: httpx2.Request) -> set[str]:
    """Return which of :class:`_Signer`'s credentials *request* carries."""
    return {name for name in ("X-Signature", "sig") if name in request.headers or name in request.url.params}


async def test_a_middlewares_declared_credentials_stay_off_a_foreign_redirect_hop() -> None:
    """Withhold what a middleware declares from a hop to another origin, though it signs the hop after the hook ran."""
    web = Web({f"{BASE}/start": "https://files.example/signed"})
    async with web.client(http=HttpOptions(), middleware=(_Signer(),)) as client:
        resp = await client.get("start", expect=RESPONSE)

    first, hop = web.sent
    assert resp.text == "ok"
    assert _signed(first) == {"X-Signature", "sig"}
    assert _signed(hop) == set()


async def test_a_middlewares_credentials_reach_a_trusted_origin() -> None:
    """Keep a middleware's credentials on a hop to an origin in ``trusted_origins``."""
    web = Web({f"{BASE}/start": "https://files.example/signed"})
    http = HttpOptions(security=SecurityOptions(trusted_origins=frozenset({"https://files.example"})))
    async with web.client(http=http, middleware=(_Signer(),)) as client:
        await client.get("start", expect=RESPONSE)

    assert all(_signed(request) == {"X-Signature", "sig"} for request in web.sent)


async def test_a_middlewares_credentials_stay_off_a_mint_hops_token_host() -> None:
    """Withhold a middleware's credentials from a mint hop, whose origin is trusted for the mint's credentials only."""
    web = Web()
    async with web.client(auth=_MintingAuth(), http=HttpOptions(), middleware=(_Signer(),)) as client:
        await client.get("data", expect=RESPONSE)

    mint_hop, call = web.sent
    assert "Authorization" in mint_hop.headers
    assert _signed(mint_hop) == set()
    assert _signed(call) == {"X-Signature", "sig"}


@pytest.mark.parametrize(
    ("redirects", "path"),
    [({}, "https://cdn.example/page?cursor=2"), ({f"{BASE}/start": "https://files.example/signed"}, "start")],
    ids=["absolute-url", "redirect"],
)
async def test_a_client_wide_header_is_withheld_from_a_foreign_origin(
    redirects: dict[str, str], path: LiteralString
) -> None:
    """Withhold a header set in ``HttpOptions.headers`` (a static key, often) from another origin, whatever its name."""
    web = Web(redirects)
    http = HttpOptions(headers={"X-Api-Key": "client-wide-secret"})
    async with web.client(auth=StaticHeaderAuth({"X-Auth": "declared"}), http=http) as client:
        await client.get(path, expect=RESPONSE)
        await client.get("x", expect=RESPONSE)

    *foreign, home = web.sent
    assert all("X-Api-Key" not in request.headers for request in foreign if request.url.host != "api.example")
    assert home.headers["X-Api-Key"] == "client-wide-secret"


async def test_a_client_wide_header_reaches_a_trusted_origin() -> None:
    """Keep a client-wide header on a hop to an origin in ``trusted_origins``."""
    web = Web({f"{BASE}/start": "https://files.example/signed"})
    http = HttpOptions(
        headers={"X-Api-Key": "k"}, security=SecurityOptions(trusted_origins=frozenset({"https://files.example"}))
    )
    async with web.client(http=http) as client:
        await client.get("start", expect=RESPONSE)

    assert all(request.headers["X-Api-Key"] == "k" for request in web.sent)


async def test_a_client_wide_negotiation_header_still_reaches_a_foreign_origin() -> None:
    """Send the client's ``User-Agent`` and its content negotiation everywhere: they name a format, not a caller."""
    negotiation = {
        "User-Agent": "acme/1",
        "Accept": "application/json",
        "Accept-Language": "fr",
        "Accept-Encoding": "br",
    }
    web = Web()
    async with web.client(http=HttpOptions(headers=negotiation)) as client:
        await client.get("https://cdn.example/x", expect=RESPONSE)

    assert {name: web.sent[0].headers[name] for name in negotiation} == negotiation


async def test_a_views_and_a_calls_headers_stay_off_a_foreign_redirect_hop() -> None:
    """Withhold a view's ``headers=`` and a call's own from a redirect to another origin, as client-wide ones are."""
    web = Web({f"{BASE}/start": "https://files.example/signed"})
    async with web.client() as client:
        view = client.with_options(headers={"X-Tenant-Key": "view-secret"})
        await view.get("start", expect=RESPONSE, headers={"X-Call-Key": "call-secret", "Accept": "text/csv"})

    home, foreign = web.sent
    assert (home.headers["X-Tenant-Key"], home.headers["X-Call-Key"]) == ("view-secret", "call-secret")
    assert "X-Tenant-Key" not in foreign.headers
    assert "X-Call-Key" not in foreign.headers
    assert foreign.headers["Accept"] == "text/csv"


async def test_a_calls_headers_reach_the_foreign_url_it_names_but_a_views_do_not() -> None:
    """Send a call's own headers to the other origin it names itself; a view's, like a client's, stay home."""
    web = Web()
    async with web.client() as client:
        view = client.with_options(headers={"X-Tenant-Key": "view-secret"})
        await view.get("https://files.example/upload", expect=RESPONSE, headers={"X-Upload-Token": "meant-for-it"})

    (sent,) = web.sent
    assert sent.headers["X-Upload-Token"] == "meant-for-it"
    assert "X-Tenant-Key" not in sent.headers


async def test_a_views_headers_reach_a_trusted_origin() -> None:
    """Keep a view's headers on a redirect hop to an origin in ``trusted_origins``."""
    web = Web({f"{BASE}/start": "https://files.example/signed"})
    http = HttpOptions(security=SecurityOptions(trusted_origins=frozenset({"https://files.example"})))
    async with web.client(http=http) as client:
        await client.with_options(headers={"X-Tenant-Key": "k"}).get("start", expect=RESPONSE)

    assert [request.headers["X-Tenant-Key"] for request in web.sent] == ["k", "k"]


@pytest.mark.parametrize(
    ("first", "following", "kept"),
    [
        ("items", "https://evil.example/p2", False),
        ("https://partner.example/items", "https://partner.example/p2", True),
        ("https://partner.example/items", "https://evil.example/p2", False),
    ],
    ids=["home-then-foreign", "foreign-then-same", "foreign-then-other"],
)
async def test_a_walks_own_headers_reach_a_later_page_only_on_the_first_pages_origin(
    first: LiteralString, following: str, *, kept: bool
) -> None:
    """Send a walk's ``headers=`` to a later page the server named only on the origin the first page went to."""
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        link = "" if len(sent) > 1 else f'<{following}>; rel="next"'
        return httpx2.Response(httpx2.codes.OK, json=[len(sent)], headers={"Link": link})

    http = HttpOptions(transport=httpx2.MockTransport(answer))
    async with Client(base_url=BASE, policy=CallPolicy(retry=None), http=http) as client:
        pages = client.paginate(first, pager=LinkHeader(reader(list[int]), items=list), headers={"X-Key": "k"})
        assert [item async for item in pages] == [1, 2]

    assert sent[0].headers["X-Key"] == "k"
    assert ("X-Key" in sent[1].headers) is kept


async def test_a_client_wide_header_named_like_the_mint_hops_own_stays_on_the_token_host() -> None:
    """Keep a mint hop's own header on its token host when the client sets one of that name client-wide."""
    web = Web()
    http = HttpOptions(headers={"X-Client-Secret": "client-wide"})
    async with web.client(auth=_MintingAuth(), http=http) as client:
        await client.get("data", expect=RESPONSE)

    mint_hop, _ = web.sent
    assert mint_hop.headers["X-Client-Secret"] == "s3cret"
