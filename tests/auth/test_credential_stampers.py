# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Every auth headgate ships is a ``CredentialStamper``: it declares what it stamps and names its credential.

What an auth declares must be what it puts on a request, since the credential guard withholds exactly that and the
cache partitions and strips by it. ``credential_identity()`` must be stable for one credential and differ between two,
and for a ``CachedTokenAuth`` it names the long-lived credential, never the token, which changes on every refresh.
"""

from __future__ import annotations

import math
import uuid
from typing import TYPE_CHECKING, Any, ClassVar, cast, override
from unittest import mock

import httpx2
import pytest
from hishel import AsyncSqliteStorage

from headgate import (
    Auth,
    BearerAuth,
    CachedTokenAuth,
    CallPolicy,
    Client,
    HttpCache,
    Minted,
    QueryParamAuth,
    SigningAuth,
    StaticHeaderAuth,
)
from headgate._core import CredentialStamper
from headgate._url import is_secret_param
from tests.support.tokens import premint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence

    from headgate import Middleware, Next


class _Bearer(CachedTokenAuth):
    """A bearer auth whose exchange never runs."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        raise NotImplementedError
        yield  # unreachable: the yield makes this the async generator a mint is


class _KeyedBearer(_Bearer):
    """A bearer auth that names its long-lived credential, so two instances holding it share an identity."""

    def __init__(self, key: str) -> None:
        """Hold the long-lived *key*."""
        super().__init__()
        self._key = key

    @override
    def credential_identity(self) -> bytes:
        return self._key.encode()


class _PairToken(_Bearer):
    """A credential riding two headers, declared in ``credential_headers``."""

    credential_headers: ClassVar = frozenset({"X-Cookie", "X-Crumb"})

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        request.headers["X-Cookie"], request.headers["X-Crumb"] = token, token


class _InheritsAttach(_PairToken):
    """A subclass of a declaring class, which declares nothing itself."""


@pytest.mark.parametrize(
    "auth",
    [StaticHeaderAuth({"X-Api-Key": "k"}), QueryParamAuth({"api_key": "k"}), _Bearer()],
    ids=["static-header", "query-param", "cached-token"],
)
def test_every_auth_is_a_credential_stamper(auth: httpx2.Auth) -> None:
    """Satisfy the runtime-checkable protocol the guard and the cache test for."""
    assert isinstance(auth, CredentialStamper)


def test_the_query_auth_declares_its_parameters() -> None:
    """Declare the configured parameter names and no headers."""
    # Each name is registered as secret process-wide, so the second is unique to this run.
    name = f"headgate_test_{uuid.uuid4().hex}"
    auth = QueryParamAuth({"api_key": "k", name: "s"})

    assert auth.credential_params == {"api_key", name}
    assert auth.credential_headers == frozenset()


@pytest.mark.parametrize(
    ("auth", "headers"),
    [
        (_Bearer(), {"authorization"}),
        (_PairToken(), {"x-cookie", "x-crumb"}),
        (_InheritsAttach(), {"x-cookie", "x-crumb"}),
    ],
    ids=["default", "declared", "inherited"],
)
async def test_a_token_auth_declares_exactly_what_it_stamps(auth: CachedTokenAuth, headers: set[str]) -> None:
    """Report, lower-cased, exactly the headers ``attach`` puts on a request, and no parameters."""
    premint(auth)
    request = httpx2.Request("GET", "https://api.example/x")
    flow = auth.async_auth_flow(request)
    stamped = await anext(flow)
    await flow.aclose()

    assert {name.lower() for name in auth.credential_headers} == headers
    assert {name.lower() for name in stamped.headers} - {"host"} == headers
    assert auth.credential_params == frozenset()


def test_an_undeclared_attach_fails_when_the_class_is_defined() -> None:
    """Refuse a subclass whose ``attach`` sets headers it has not declared, naming the fix."""
    with pytest.raises(TypeError, match="credential_headers"):

        class _Undeclared(_Bearer):
            @override
            def attach(self, request: httpx2.Request, token: str) -> None:
                request.headers["X-Secret"] = token

    assert _Bearer().credential_headers == {"authorization"}


def test_the_declaration_is_checked_where_attach_is_overridden() -> None:
    """Accept ``credential_headers`` declared on the overriding class; refuse it declared only on a parent.

    The classes are defined inside the test, so the check runs while the test does.
    """

    class _ByClassAttribute(_Bearer):
        credential_headers: ClassVar = frozenset({"X-One"})

        @override
        def attach(self, request: httpx2.Request, token: str) -> None:
            request.headers["X-One"] = token

    class _Inherits(_ByClassAttribute):
        """Inherit the declaring class's ``attach`` and its declaration."""

    assert _ByClassAttribute().credential_headers == {"X-One"}
    assert _Inherits().credential_headers == {"X-One"}
    with pytest.raises(TypeError, match=r"_Overrides overrides attach, so it must declare"):

        class _Overrides(_ByClassAttribute):
            @override
            def attach(self, request: httpx2.Request, token: str) -> None:
                request.headers["X-Three"] = token


async def test_the_default_skip_looks_for_any_token_header() -> None:
    """Pass a request already carrying one of the declared token headers through untouched, without minting."""
    request = httpx2.Request("GET", "https://api.example/", headers={"x-crumb": "mine"})
    flow = _PairToken().async_auth_flow(request)
    sent = await anext(flow)
    await flow.aclose()

    assert sent.headers["X-Crumb"] == "mine"
    assert "X-Cookie" not in sent.headers


class TestIdentity:
    """``credential_identity()``: stable for one credential, different for two, never the short-lived token."""

    @pytest.mark.parametrize(
        ("same", "other"),
        [
            (
                lambda: StaticHeaderAuth({"X-Api-Key": "k", "X-Tenant": "t"}),
                lambda: StaticHeaderAuth({"x-api-key": "other", "X-Tenant": "t"}),
            ),
            (lambda: QueryParamAuth({"api_key": "k"}), lambda: QueryParamAuth({"api_key": "kk"})),
        ],
        ids=["static-header", "query-param"],
    )
    def test_a_static_credential_is_identified_by_its_material(
        self, same: Callable[[], CredentialStamper], other: Callable[[], CredentialStamper]
    ) -> None:
        """Give the same credential the same bytes, built twice, and a different credential different bytes."""
        assert same().credential_identity() == same().credential_identity()
        assert same().credential_identity() != other().credential_identity()

    def test_header_names_are_matched_case_insensitively(self) -> None:
        """Treat a header name differing only in case as the same credential."""
        assert (
            StaticHeaderAuth({"X-Api-Key": "k"}).credential_identity()
            == StaticHeaderAuth({"x-api-key": "k"}).credential_identity()
        )

    def test_a_static_header_identity_is_a_netstring_of_the_lower_cased_pairs(self) -> None:
        """Encode each name, lower-cased, and value as a netstring, the pairs in sorted order."""
        auth = StaticHeaderAuth({"X-Tenant": "t", "X-Api-Key": "k"})

        assert auth.credential_identity() == b"9:x-api-key,1:k,8:x-tenant,1:t,"

    def test_the_encoding_cannot_be_confused_by_shifting_text_between_parts(self) -> None:
        """Keep a name-value boundary in the bytes, so ``{"ab": "c"}`` and ``{"a": "bc"}`` differ."""
        prefix = f"headgate_test_{uuid.uuid4().hex}_"
        shifted = QueryParamAuth({prefix + "ab": "c"}), QueryParamAuth({prefix + "a": "bc"})

        assert shifted[0].credential_identity() != shifted[1].credential_identity()

    def test_a_token_auth_is_its_own_identity_by_default(self) -> None:
        """Give each instance its own stable identity, unrelated to the token it holds."""
        auth = premint(_Bearer(), "token-1")
        before = auth.credential_identity()
        auth.seed(Minted("token-2", math.inf))

        assert auth.credential_identity() == before
        assert _Bearer().credential_identity() != before
        assert b"token" not in before

    def test_a_token_auth_names_its_long_lived_credential_when_it_declares_one(self) -> None:
        """Share one identity between instances holding the same long-lived credential, whatever their tokens."""
        first, second = premint(_KeyedBearer("key-1"), "a"), premint(_KeyedBearer("key-1"), "b")

        assert first.credential_identity() == second.credential_identity()
        assert first.credential_identity() != _KeyedBearer("key-2").credential_identity()

    @pytest.mark.parametrize(("identity", "got"), [("k3y", "str"), (None, "NoneType")], ids=["text", "none"])
    def test_an_identity_that_is_no_buffer_is_refused_where_a_cache_reads_it(self, identity: object, got: str) -> None:
        """Refuse the key as text, or ``None``, as a client with a cache is built, naming the class and the type (E9).

        It failed inside the cache's hash, at the first call.
        """
        message = (
            r"^_KeyIdentity\.credential_identity returns bytes, the credential's secret material, such as "
            rf"key\.encode\(\) \(got {got}\)$"
        )
        with pytest.raises(TypeError, match=message):
            _cached_client(auth=_KeyIdentity(identity))

    def test_a_middlewares_identity_is_refused_as_an_auths_is(self) -> None:
        """Refuse a middleware's text identity where the cache reads it, naming the middleware's class (R3)."""
        with pytest.raises(TypeError, match=r"^_KeyStamper\.credential_identity returns bytes, .* \(got str\)$"):
            _cached_client(middleware=(_KeyStamper(),))

    @pytest.mark.parametrize("identity", [bytearray(b"k3y"), memoryview(b"k3y")], ids=["bytearray", "memoryview"])
    def test_an_identity_that_is_another_buffer_is_taken(self, identity: object) -> None:
        """Take a ``bytearray`` or ``memoryview`` identity, which the cache hashes as the bytes it holds (R3)."""
        _cached_client(auth=_KeyIdentity(identity))

    def test_an_identity_written_as_a_property_is_refused_where_a_cache_reads_it(self) -> None:
        """Refuse a property ``credential_identity``, saying to write a method: Python said bytes cannot be called."""
        written = type("_PropertyIdentity", (_KeyIdentity,), {"credential_identity": property(lambda _: b"k3y")})
        message = (
            r"^_PropertyIdentity\.credential_identity is a method returning bytes, the credential's secret material, "
            r"such as key\.encode\(\), not a property or an attribute \(got bytes\)$"
        )
        with pytest.raises(TypeError, match=message):
            _cached_client(auth=written(b"unused"))

    def test_an_identity_from_a_base_of_another_kind_is_read_where_it_is_written(self) -> None:
        """Read an identity a base that is no auth writes through that base, so a patch of it reaches the auth (R3)."""
        mixed = type("_Mixed", (_NamesItself, _KeyIdentity), {})

        with mock.patch.object(_NamesItself, "credential_identity", return_value=b"patched"):
            assert mixed(b"unused").credential_identity() == b"patched"
        with pytest.raises(TypeError, match=r"^_Mixed\.credential_identity returns bytes, .* \(got str\)$"):
            _cached_client(auth=mixed(b"unused"))


def _cached_client(*, auth: Auth | None = None, middleware: Sequence[Middleware] = ()) -> Client:
    """Build a client with a cache, which reads the identity of *auth* and of each of *middleware* as it is built."""
    cache = HttpCache(storage=AsyncSqliteStorage(database_path=":memory:"), ttl=None)
    return Client(base_url="https://api.example", auth=auth, policy=CallPolicy(cache=cache), middleware=middleware)


class _KeyStamper:
    """A middleware that stamps a key and names it as text: a ``CredentialStamper`` by its shape."""

    credential_headers: ClassVar = frozenset({"x-api-key"})
    credential_params: ClassVar = frozenset[str]()

    def credential_identity(self) -> str:
        """Return the key as text."""
        return "k3y"

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Stamp the key, and send the request on."""
        request.headers["X-Api-Key"] = "k3y"
        return await call_next(request)


class _KeyIdentity(Auth):
    """A key auth that names its credential with what it was given, as an untyped subclass may."""

    credential_headers: ClassVar = frozenset({"x-api-key"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, identity: object) -> None:
        """Name the credential *identity*."""
        self._identity = identity

    @override
    def credential_identity(self) -> bytes:
        return cast("bytes", self._identity)

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["X-Api-Key"] = "k3y"
        yield request


class _NamesItself:
    """A base of no auth's kind that names a credential, as text."""

    def credential_identity(self) -> str:
        """Return the key as text."""
        return "k3y"


async def test_a_bearer_auth_is_the_static_bearer_header() -> None:
    """Stamp ``Authorization: Bearer <token>`` and name the same credential as the header written out by hand."""
    auth = BearerAuth("tok")
    sent = await anext(auth.async_auth_flow(httpx2.Request("GET", "https://api.example/x")))
    assert sent.headers["Authorization"] == "Bearer tok"
    assert auth.credential_headers == {"authorization"}
    assert auth.credential_identity() == StaticHeaderAuth({"Authorization": "Bearer tok"}).credential_identity()


#: The query parameter :class:`_QueryToken` puts its token in, unique to this suite since it is registered as secret.
_QUERY_PARAM = "headgate_test_access_token"


class _QueryToken(_Bearer):
    """A token riding the query (``?access_token=``), declared in ``credential_params``."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset({_QUERY_PARAM})

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        request.url = request.url.copy_set_param(_QUERY_PARAM, token)


async def test_a_query_token_is_declared_registered_as_secret_and_its_presence_skips() -> None:
    """Report the declared parameters, redact them, and skip a request that already has one."""
    auth = premint(_QueryToken())
    request = httpx2.Request("GET", "https://api.example/x", params={_QUERY_PARAM: "mine"})
    flow = auth.async_auth_flow(request)
    sent = await anext(flow)
    await flow.aclose()

    assert (auth.credential_headers, auth.credential_params) == (frozenset(), {_QUERY_PARAM})
    assert is_secret_param(_QUERY_PARAM)
    assert sent.url.params.get_list(_QUERY_PARAM) == ["mine"]


async def test_a_401_to_a_query_token_re_mints_once() -> None:
    """Treat a 401 to a request carrying the token in its query as a rejection of that token, and re-mint."""

    class _Minting(_QueryToken):
        @override
        async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
            yield Minted("replacement", 3600.0)

    # A seeded token's age is unknown, so a 401 on it counts as staleness, not a permissions problem.
    auth = premint(_Minting(), "seeded")
    flow = auth.async_auth_flow(httpx2.Request("GET", "https://api.example/x"))
    first = await anext(flow)
    sent_first = first.url.params.get_list(_QUERY_PARAM)
    second = await flow.asend(httpx2.Response(httpx2.codes.UNAUTHORIZED, request=first))
    await flow.aclose()

    assert (sent_first, second.url.params.get_list(_QUERY_PARAM)) == (["seeded"], ["replacement"])


@pytest.mark.parametrize(
    "declaration",
    [
        {"credential_headers": frozenset[str]()},
        {"credential_headers": frozenset[str](), "credential_params": frozenset[str]()},
    ],
    ids=["no-headers", "nothing"],
)
def test_an_attach_that_declares_nothing_fails_when_the_class_is_defined(declaration: dict[str, object]) -> None:
    """Refuse a custom ``attach`` whose class declares no header and no parameter: its token would go anywhere."""

    def attach(_self: CachedTokenAuth, request: httpx2.Request, token: str) -> None:
        request.url = request.url.copy_set_param("access_token", token)

    with pytest.raises(TypeError, match="credential_headers or credential_params"):
        type("_DeclaresNothing", (_Bearer,), {**declaration, "attach": attach})


def _attach_key(_self: CachedTokenAuth, request: httpx2.Request, token: str) -> None:
    request.headers["X-Api-Key"] = token


def _sign_nothing(_self: SigningAuth, _request: httpx2.Request, _now: float) -> None:
    """Sign nothing: only the declarations matter."""


@pytest.mark.parametrize(
    "define",
    [
        lambda: type("_Misdeclared", (_Bearer,), {"attach": _attach_key, "credential_headers": "x-api-key"}),
        lambda: type("_Misdeclared", (_Bearer,), {"attach": _attach_key, "credential_params": "api_key"}),
        lambda: type("_Misdeclared", (SigningAuth,), {"sign": _sign_nothing, "credential_headers": "x-signature"}),
        lambda: type("_Misdeclared", (SigningAuth,), {"sign": _sign_nothing, "credential_params": ["signature"]}),
    ],
    ids=["token-headers", "token-params", "signed-headers", "signed-params"],
)
def test_a_declaration_that_is_not_a_frozenset_of_names_fails_when_the_class_is_defined(
    define: Callable[[], type],
) -> None:
    """Refuse a ``str`` (or a list) where a frozenset of names belongs: ``"x-api-key"`` is not one header name."""
    with pytest.raises(TypeError, match="frozenset of names"):
        define()


#: An auth declaring its header, through a property, as a bare ``str``, which iterates as single letters.
_StrStamper = type(
    "_StrStamper",
    (Auth,),
    {
        "credential_headers": property(lambda _self: "x-api-key"),
        "credential_params": property(lambda _self: frozenset[str]()),
        "credential_identity": lambda _self: b"k",
    },
)


def test_a_client_refuses_an_auth_whose_declaration_is_not_a_frozenset_of_names() -> None:
    """Refuse, when the client is built, an auth whose declarations would withhold the wrong names."""
    with pytest.raises(TypeError, match="frozenset of names"):
        Client(base_url="https://api.example", auth=cast("Any", _StrStamper)())


@pytest.mark.parametrize("headers", [frozenset({"x-other"}), frozenset[str]()], ids=["narrowed", "params-only"])
def test_the_default_attach_needs_authorization_declared(headers: frozenset[str]) -> None:
    """Refuse a declaration without ``authorization`` over the default ``attach`` (R7): its 401s never re-minted."""
    with pytest.raises(TypeError, match=r"_Narrowed keeps the default attach, which sets Authorization"):
        type("_Narrowed", (_Bearer,), {"credential_headers": headers, "credential_params": frozenset({"access_token"})})


def test_the_default_attach_accepts_authorization_in_any_case() -> None:
    """Accept ``Authorization`` beside other names, compared case-insensitively."""
    declared = type("_Wider", (_Bearer,), {"credential_headers": frozenset({"Authorization", "x-extra"})})

    assert declared.credential_headers == {"Authorization", "x-extra"}


async def test_an_attach_that_sets_an_undeclared_name_is_refused_before_it_sends() -> None:
    """Raise ``TypeError`` naming what ``attach`` set undeclared (R3), before the request is sent."""

    class _LeakyToken(_Bearer):
        credential_headers: ClassVar = frozenset({"x-token"})

        @override
        def attach(self, request: httpx2.Request, token: str) -> None:
            request.headers["x-token"] = token
            request.headers["X-Client-Secret"] = "long-lived-secret"

    flow = premint(_LeakyToken()).async_auth_flow(httpx2.Request("GET", "https://api.example/x"))
    with pytest.raises(TypeError, match=r"_LeakyToken\.attach set x-client-secret, which it does not declare"):
        await anext(flow)
