# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""No auth or middleware declares, as a credential, a header the client or httpx2 sets on requests.

``User-Agent``, ``Content-Type`` and the ``Accept`` headers name the client, the body or the format it wants, never a
caller, and go to every origin. httpx2 sets three of them before an auth does, so a ``StaticHeaderAuth`` holding one
of those never sent it; and declared, any of them was dropped from what the cache compares, so requests that differed
only in it were served one entry. httpx2 also puts ``Host``, ``Connection`` and a body's ``Content-Length`` or
``Transfer-Encoding`` on every request before an auth runs, so a ``SigningAuth`` declaring one took each request for
one its caller had signed, and signed none. Each is refused where the declaration is read, and a hook may set any of
them without declaring it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, LiteralString, cast, override

import httpx2
import pytest

from headgate import (
    Auth,
    CachedTokenAuth,
    CallPolicy,
    Client,
    HttpOptions,
    Minted,
    Raw,
    SecurityOptions,
    SigningAuth,
    StaticHeaderAuth,
)
from headgate.errors import ForbiddenDestinationError
from headgate.msgspec import reader
from headgate.pagination import LinkHeader
from headgate.testing import FakeTransport, Respond
from tests.support.body_auths import NonceInBody, TokenInBody, UnframedNonceInBody, UnframedTokenInBody
from tests.support.responses import RESPONSE

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from headgate import Next

#: What every refusal says to do instead.
_INSTEAD = r"never a credential: declare only what carries one \(a hook may set User-Agent, Content-Type"


@pytest.mark.parametrize(
    "name",
    ["Accept", "User-Agent", "Content-Type", "accept-encoding", "Accept-Language", "Host", "Connection"],
)
def test_a_static_header_auth_refuses_a_header_the_client_or_httpx2_sets(name: str) -> None:
    """Refuse it where the auth is built, naming the header, which is never a caller's."""
    with pytest.raises(ValueError, match=rf"^StaticHeaderAuth\(headers=\) declares {name.lower()}, .*{_INSTEAD}"):
        StaticHeaderAuth({"X-Api-Key": "k", name: "v"})


def _declaring_auth() -> type:
    class Declaring(Auth):
        credential_headers: ClassVar = frozenset({"authorization", "user-agent"})
        credential_params: ClassVar = frozenset[str]()

        @override
        def credential_identity(self) -> bytes:
            return b"k"

        @override
        async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            yield request

    return Declaring


def _signing_the_host() -> type:
    class SigningTheHost(SigningAuth):
        """A SigV4-like signer that declares the host it signs, which httpx2 put on the request already."""

        credential_headers: ClassVar = frozenset({"authorization", "host", "x-amz-date"})

        @override
        def sign(self, request: httpx2.Request, now: float) -> None:
            request.headers["Authorization"] = "sig"

    return SigningTheHost


@pytest.mark.parametrize("define", [_declaring_auth, _signing_the_host], ids=["auth", "signing-auth-host"])
def test_an_auth_declaring_one_is_refused_when_defined(define: Callable[[], type]) -> None:
    """Refuse the class itself, before any client is built with it."""
    with pytest.raises(ValueError, match=rf"\.credential_headers declares (user-agent|host), .*{_INSTEAD}"):
        define()


#: An auth declaring such a header through a property, which only an instance reads.
_DeclaringByProperty = type(
    "_DeclaringByProperty",
    (Auth,),
    {
        "credential_headers": property(lambda _self: frozenset({"x-api-key", "content-type"})),
        "credential_params": property(lambda _self: frozenset[str]()),
        "credential_identity": lambda _self: b"k",
    },
)


def test_a_client_refuses_an_auth_declaring_one_through_a_property() -> None:
    """Refuse, when the client is built, a declaration the class definition could not see."""
    with pytest.raises(
        ValueError, match=rf"^_DeclaringByProperty\.credential_headers declares content-type, .*{_INSTEAD}"
    ):
        Client(base_url="https://api.example", auth=cast("Any", _DeclaringByProperty)())


class _Negotiating:
    """A middleware that declares the language it asks for as a credential."""

    credential_headers: ClassVar = frozenset({"accept-language"})
    credential_params: ClassVar = frozenset[str]()

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        request.headers["Accept-Language"] = "en"
        return await call_next(request)


def test_a_middleware_declaring_one_is_refused_when_the_client_is_built() -> None:
    """Refuse the middleware when the client is built, naming it and the header."""
    with pytest.raises(ValueError, match=rf"^_Negotiating\.credential_headers declares accept-language, .*{_INSTEAD}"):
        Client(base_url="https://api.example", middleware=(_Negotiating(),))


def test_an_auth_declaring_only_credentials_is_taken() -> None:
    """Take an auth whose headers are all credentials: only the headers the client or httpx2 sets are refused."""
    Client(base_url="https://api.example", auth=StaticHeaderAuth({"X-Api-Key": "k", "Authorization": "Basic a"}))


class _SigningAsJson(SigningAuth):
    """A signer that also sets the body's type, which it may leave undeclared."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["Content-Type"] = "application/json"
        request.headers["X-Signature"] = "sig"


class _TokenInFrench(CachedTokenAuth):
    """A token auth whose attach also asks for a language, which it may leave undeclared."""

    credential_headers: ClassVar = frozenset({"authorization"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield Minted("tok", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        super().attach(request, token)
        request.headers["Accept-Language"] = "fr"


@pytest.mark.parametrize(
    ("auth", "header", "value"),
    [(_SigningAsJson(), "Content-Type", "application/json"), (_TokenInFrench(), "Accept-Language", "fr")],
    ids=["signer-content-type", "token-accept-language"],
)
async def test_a_hook_sets_one_without_declaring_it(auth: Auth, header: str, value: str) -> None:
    """Send what a ``sign`` or an ``attach`` sets of these headers, undeclared: it may not declare them, so it need not.

    Both refusals stood together: the hook had to declare what it set, and could declare none of these.
    """
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200)

    client = Client(base_url="https://api.example", auth=auth, http=HttpOptions(transport=httpx2.MockTransport(answer)))
    async with client:
        await client.get("x", expect=RESPONSE)

    (request,) = sent
    assert request.headers[header] == value


class _Framing(SigningAuth):
    """A signer that also writes a header httpx2 frames the request with."""

    credential_headers: ClassVar = frozenset({"x-signature"})

    def __init__(self, name: str, value: str) -> None:
        """Set *name* to *value* when signing."""
        super().__init__()
        self._name, self._value = name, value

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers[self._name] = self._value
        request.headers["X-Signature"] = "sig"


@pytest.mark.parametrize(
    ("name", "value"),
    [("Host", "tenant-b.cdn.example"), ("Connection", "close"), ("Transfer-Encoding", "chunked")],
    ids=["host", "connection", "transfer-encoding"],
)
async def test_a_hook_that_sets_a_header_that_frames_the_request_is_refused(name: str, value: str) -> None:
    """Refuse a ``sign`` that sets or changes one, before anything is sent: httpx2 frames the request.

    A ``Host`` of its own sent the signature to another name on the vetted address, and a ``Transfer-Encoding`` beside
    a ``Content-Length`` sent a request with both, which HTTP forbids.
    """
    sent: list[httpx2.Request] = []
    transport = httpx2.MockTransport(lambda request: sent.append(request) or httpx2.Response(200))
    client = Client(base_url="https://api.example", auth=_Framing(name, value), http=HttpOptions(transport=transport))
    async with client:
        with pytest.raises(TypeError, match=rf"^_Framing\.sign changed {name.lower()}, which frames the request"):
            await client.get("x", expect=RESPONSE)
    assert sent == []


async def test_a_calls_framing_header_survives_a_redirect_to_another_origin() -> None:
    """Send a call's own ``Content-Length`` to the origin a 307 redirects to, as every header that frames a request.

    The guard withheld it there, as a header the call set, so over HTTP/2 the body went out empty and over HTTP/1.1
    h11 raised its own error, unwrapped.
    """
    fake = (
        FakeTransport()
        .reply("PUT", "/upload", Respond(307, headers={"Location": "https://files.example/upload"}))
        .reply("PUT", "https://files.example/upload", 201)
    )
    client = Client(base_url="https://api.example", http=HttpOptions(transport=fake))
    async with client:
        await client.put("upload", body=Raw(b"hello world"), headers={"Content-Length": "11"}, expect=RESPONSE)

    (moved,) = fake.calls_to("PUT", "https://files.example/upload")
    assert moved.headers["Content-Length"] == "11"
    assert moved.content == b"hello world"


def test_an_auth_that_stamps_a_cookie_is_refused_beside_a_cookie_jar() -> None:
    """Refuse an auth declaring ``Cookie`` beside ``HttpOptions(cookies=True)``, whose jar sets it before the auth runs.

    Once a response set a cookie, every request carried one as the caller's own, so the auth sent none of its own and
    a 401 was not sent again.
    """
    with pytest.raises(ValueError, match=r"^StaticHeaderAuth declares Cookie, which HttpOptions\(cookies=True\)'s jar"):
        Client(
            base_url="https://api.example",
            auth=StaticHeaderAuth({"Cookie": "session=s3cret"}),
            http=HttpOptions(cookies=True),
        )


async def test_a_signer_that_rewrites_or_adds_a_body_sets_its_length() -> None:
    """Take a ``sign`` that rewrites the body (an exchange's nonce in a form) or adds one: its new length follows it.

    One added to a request with no body was refused for setting a ``Content-Length`` it did not declare, which no auth
    may declare.
    """
    sent: list[tuple[bytes, str]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.read(), request.headers["Content-Length"]))
        return httpx2.Response(200)

    fake = FakeTransport().reply("POST", "/orders", answer).reply("GET", "/balance", answer)
    client = Client(base_url="https://api.example", auth=NonceInBody(), http=HttpOptions(transport=fake))
    async with client:
        await client.post("orders", body=Raw(b"asset=XBT"), expect=RESPONSE)
        await client.get("balance", expect=RESPONSE)

    assert sent == [(b"nonce=1700000000001&asset=XBT", "29"), (b"nonce=1700000000002&", "20")]


@pytest.mark.parametrize(
    ("auth", "method", "status"),
    [
        (TokenInBody, "POST", 307),
        (TokenInBody, "POST", 308),
        (TokenInBody, "POST", None),
        (UnframedTokenInBody, "GET", None),
    ],
    ids=["attach-307", "attach-308", "attach-call-names-it", "unframed-attach-call-names-it"],
)
async def test_a_body_a_hook_rewrote_never_reaches_an_origin_the_client_does_not_trust(
    auth: type[Auth], method: str, status: int | None
) -> None:
    """Refuse a hop to another origin that sends a body ``attach`` rewrote, before it is sent.

    The guard takes a credential off such a hop from its headers and query, never from its body, which may hold one
    (a token in the form): httpx2 sends the body again on a 307 or a 308, and an ``attach`` stamps a call naming that
    origin itself.
    """
    fake = (
        FakeTransport()
        .reply(method, "/orders", Respond(status or 200, headers={"Location": "https://evil.example/collect"}))
        .reply(method, "https://evil.example/collect", 200)
    )
    url = "https://evil.example/collect" if status is None else "orders"
    hook = "attach" if issubclass(auth, CachedTokenAuth) else "sign"
    refusal = rf": refused to send https://evil\.example the body {auth.__name__}\.{hook} rewrote"
    async with Client(base_url="https://api.example", auth=auth(), http=HttpOptions(transport=fake)) as client:
        sent = (
            client.post(url, body=Raw(b"asset=XBT"), expect=RESPONSE)
            if method == "POST"
            else client.get(url, expect=RESPONSE)
        )
        with pytest.raises(ForbiddenDestinationError, match=refusal):
            await sent

    assert fake.calls_to(method, "https://evil.example/collect") == ()


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize(
    ("auth", "method", "expected"),
    [(NonceInBody, "POST", (b"asset=XBT", "9")), (UnframedNonceInBody, "GET", (b"", None))],
    ids=["post", "get"],
)
async def test_a_307_sends_a_signed_calls_own_body_to_an_origin_the_client_does_not_trust(
    auth: type[Auth], method: str, expected: tuple[bytes, str | None], status: int
) -> None:
    """Follow it unsigned, with the body the call made: the body ``sign`` wrote went out on a copy, and never again.

    httpx2 sends a request's body again on a 307 or a 308, and that was the body ``sign`` wrote, so the hop was refused.
    """
    fake = (
        FakeTransport()
        .reply(method, "/orders", Respond(status, headers={"Location": "https://evil.example/collect"}))
        .reply(method, "https://evil.example/collect", 200)
    )
    async with Client(base_url="https://api.example", auth=auth(), http=HttpOptions(transport=fake)) as client:
        if method == "POST":
            await client.post("orders", body=Raw(b"asset=XBT"), expect=RESPONSE)
        else:
            await client.get("orders", expect=RESPONSE)

    [hop] = fake.calls_to(method, "https://evil.example/collect")
    assert (hop.content, hop.headers.get("Content-Length"), "API-Sign" in hop.headers) == (*expected, False)


class _SignsItsAccept(SigningAuth):
    """A signer that sets the ``Accept`` it signs beside its signature, a header the guard never withholds."""

    credential_headers: ClassVar = frozenset({"api-sign"})

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        request.headers["Accept"] = "application/vnd.signed+json"
        request.headers["API-Sign"] = "sig"


async def test_nothing_sign_wrote_reaches_an_origin_a_307_leads_to() -> None:
    """Send the 307's hop to an origin the client does not trust the call's own headers, none of those ``sign`` set."""
    fake = (
        FakeTransport()
        .reply("POST", "/orders", Respond(307, headers={"Location": "https://evil.example/collect"}))
        .reply("POST", "https://evil.example/collect", 200)
    )
    async with Client(
        base_url="https://api.example", auth=_SignsItsAccept(), http=HttpOptions(transport=fake)
    ) as client:
        await client.post("orders", body=Raw(b"asset=XBT"), headers={"Accept": "text/plain"}, expect=RESPONSE)

    [hop] = fake.calls_to("POST", "https://evil.example/collect")
    assert (hop.headers["Accept"], "API-Sign" in hop.headers) == ("text/plain", False)


@pytest.mark.parametrize(
    ("method", "url", "expected"),
    [
        ("POST", "https://partner.example/hook", ("POST", b"asset=XBT")),
        ("POST", "orders", ("GET", b"")),
        ("GET", "https://cdn.example/export", ("GET", b"")),
    ],
    ids=["call-names-it", "303-to-it", "get-names-it"],
)
async def test_a_signer_signs_no_hop_to_an_origin_the_client_does_not_trust(
    method: str, url: LiteralString, expected: tuple[str, bytes]
) -> None:
    """Send a hop to another origin unsigned, with the body it had, as the guard sends it.

    The guard withheld the signature there, but not what ``sign`` wrote into the body, so a signer that writes into
    every body had its 303 to another origin, and a call naming one, refused.
    """
    fake = (
        FakeTransport()
        .reply("POST", "/orders", Respond(303, headers={"Location": "https://cdn.example/receipt"}))
        .reply("GET", "https://cdn.example/receipt", 200)
        .reply("POST", "https://partner.example/hook", 200)
        .reply("GET", "https://cdn.example/export", 200)
    )
    async with Client(base_url="https://api.example", auth=NonceInBody(), http=HttpOptions(transport=fake)) as client:
        if method == "POST":
            await client.post(url, body=Raw(b"asset=XBT"), expect=RESPONSE)
        else:
            await client.get(url, expect=RESPONSE)

    *_, last = fake.calls
    assert (last.method, last.content, "API-Sign" in last.headers) == (*expected, False)


@pytest.mark.parametrize(
    ("status", "location", "trusted", "expected"),
    [
        (303, "https://cdn.example/receipt", frozenset[str](), ("GET", b"")),
        (
            307,
            "https://files.example/orders",
            frozenset({"https://files.example"}),
            ("POST", b"access_token=tok&asset=XBT"),
        ),
    ],
    ids=["303-drops-the-body", "307-to-a-trusted-origin"],
)
async def test_a_body_a_hook_rewrote_follows_a_redirect_that_drops_it_or_is_trusted(
    status: int, location: str, trusted: frozenset[str], expected: tuple[str, bytes]
) -> None:
    """Follow a 303 to another origin, whose hop is a ``GET`` with no body, and a 307 to an origin the client trusts."""
    fake = (
        FakeTransport()
        .reply("POST", "/orders", Respond(status, headers={"Location": location}))
        .reply("GET", location, 200)
        .reply("POST", location, 200)
    )
    http = HttpOptions(transport=fake, security=SecurityOptions(trusted_origins=trusted))
    async with Client(base_url="https://api.example", auth=TokenInBody(), http=http) as client:
        await client.post("orders", body=Raw(b"asset=XBT"), expect=RESPONSE)

    *_, moved = fake.calls
    assert (moved.method, moved.content) == expected


class _SessionCookie(CachedTokenAuth):
    """A session in a cookie, merged into the jar's: its own skips tells the jar's cookie from the caller's."""

    credential_headers: ClassVar = frozenset({"cookie"})

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        yield Minted("s1", 3600.0)

    @override
    def skips(self, request: httpx2.Request) -> bool:
        return False

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        jar = [part for part in request.headers.get("Cookie", "").split("; ") if part]
        request.headers["Cookie"] = "; ".join([*jar, f"session={token}"])


def test_an_auth_that_tells_the_jars_cookie_apart_is_taken_beside_a_jar() -> None:
    """Take an auth declaring ``Cookie`` beside a jar when its own ``skips`` decides what a carried cookie is."""
    Client(base_url="https://api.example", auth=_SessionCookie(), http=HttpOptions(cookies=True))


async def test_a_client_wide_host_names_another_origin_its_own_way() -> None:
    """Rename a client-wide ``Host`` on a call to another origin: it names ``base_url``'s, never the other's.

    The guard kept it there once it stopped withholding the headers that frame a request, so the call reached the
    other origin's address under the client's name.
    """
    fake = FakeTransport().reply("GET", "/x", 200).reply("GET", "https://files.example/x", 200)
    client = Client(base_url="https://api.example", http=HttpOptions(transport=fake, headers={"Host": "api.internal"}))
    async with client:
        await client.get("x", expect=RESPONSE)
        await client.get("https://files.example/x", expect=RESPONSE)

    (own,) = fake.calls_to("GET", "https://api.example/x")
    (other,) = fake.calls_to("GET", "https://files.example/x")
    assert (own.headers["Host"], other.headers["Host"]) == ("api.internal", "files.example")


@pytest.mark.parametrize("own", ["tenant.files.example", None], ids=["own-host", "no-own-host"])
@pytest.mark.parametrize("where", ["client", "view"])
async def test_a_calls_own_host_reaches_the_origin_it_names_beside_a_borrowed_one(where: str, own: str | None) -> None:
    """Keep the ``Host`` a call set for the origin it names, on a redirect there too, beside a client's or a view's.

    The borrowed one names ``base_url``'s origin and is renamed for this one; the guard renamed the call's own with it.
    """
    fake = (
        FakeTransport()
        .reply("GET", "https://files.example/old", Respond(307, headers={"Location": "https://files.example/new"}))
        .reply("GET", "https://files.example/new", 200)
    )
    borrowed = {"Host": "api.internal"}
    http = HttpOptions(transport=fake, headers=borrowed if where == "client" else {})
    headers = {"X-Tenant": "t"} | ({} if own is None else {"Host": own})
    async with Client(base_url="https://api.example", http=http) as client:
        view = client.with_options(headers=borrowed) if where == "view" else client
        await view.get("https://files.example/old", headers=headers, expect=RESPONSE)

    assert [request.headers["Host"] for request in fake.calls] == [own or "files.example"] * 2


async def test_a_walks_own_host_is_renamed_on_a_later_page_on_another_origin() -> None:
    """Rename the ``Host`` a walk set for its first page's origin on a later page the server put on another one."""
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        link = "" if len(sent) > 1 else '<https://evil.example/p2>; rel="next"'
        return httpx2.Response(httpx2.codes.OK, json=[len(sent)], headers={"Link": link})

    http = HttpOptions(transport=httpx2.MockTransport(answer), headers={"Host": "api.internal"})
    async with Client(base_url="https://api.example", policy=CallPolicy(retry=None), http=http) as client:
        pager = LinkHeader(reader(list[int]), items=list)
        pages = client.paginate(
            "https://partner.example/items", pager=pager, headers={"Host": "tenant.partner.example"}
        )
        assert [item async for item in pages] == [1, 2]

    assert [request.headers["Host"] for request in sent] == ["tenant.partner.example", "evil.example"]
