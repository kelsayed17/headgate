# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``CassetteFilter``: vcrpy filters built from headgate's secrets, and auth hops kept out of the cassette."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, override

import httpx2
import pytest

from headgate import CachedTokenAuth, CallPolicy, Client, HttpOptions, Minted, Rate, as_bytes
from headgate._auth import AUTH_SENDING
from headgate.testing import CassetteFilter, FakeTransport

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_BASE = "https://api.example.test"
_MINT_URL = "https://auth.example.test/token"


@dataclass
class _VcrRequest:
    """The part of a vcrpy request the filter reads and rewrites."""

    uri: str
    body: bytes | None = None


class _Stamper:
    """An auth that declares the credentials it stamps."""

    @property
    def credential_headers(self) -> frozenset[str]:
        """Name the header it sets."""
        return frozenset({"X-Api-Key"})

    @property
    def credential_params(self) -> frozenset[str]:
        """Name the query parameter it sets."""
        return frozenset({"appid"})

    def credential_identity(self) -> bytes:
        """Return the secret."""
        return b"secret"


def test_the_config_filters_the_credential_headers_and_what_auths_declare() -> None:
    """Filter the standard credential headers, the stamper's names, and the names given."""
    config = CassetteFilter(auths=(_Stamper(),), headers=("X-Session",), params=("user_key",)).vcr_config()

    assert config["filter_headers"] == ["authorization", "cookie", "proxy-authorization", "x-api-key", "x-session"]
    assert config["filter_query_parameters"] == ["appid", "user_key"]


def test_a_recorded_request_has_its_secret_query_values_redacted() -> None:
    """Redact every well-known or registered secret parameter and the userinfo, keeping the rest of the URI."""
    cassettes = CassetteFilter()
    recorded = cassettes.before_record_request(_VcrRequest("https://user:pw@h.test/x?api_key=s3cret&page=2"))

    assert recorded is not None
    assert recorded.uri == "https://***@h.test/x?api_key=***&page=2"


def test_a_recorded_response_loses_its_cookies() -> None:
    """Drop ``Set-Cookie`` from the recorded response and keep every other header."""
    response: dict[str, object] = {"headers": {"Set-Cookie": ["session=1"], "Content-Type": ["text/plain"]}}
    assert CassetteFilter().before_record_response(response) == {"headers": {"Content-Type": ["text/plain"]}}


def test_a_recorded_response_loses_the_credential_headers_the_filter_names() -> None:
    """Drop the filter's credential headers from a recorded response too: a server may echo or issue one."""
    response: dict[str, object] = {"headers": {"X-Session": ["s3cret"], "Content-Type": ["text/plain"]}}
    recorded = CassetteFilter(headers=("X-Session",)).before_record_response(response)
    assert recorded == {"headers": {"Content-Type": ["text/plain"]}}


_SIGNED = "https://cdn.test/file?X-Amz-Signature=abc123&part=1"
_REDACTED = "https://cdn.test/file?X-Amz-Signature=***&part=1"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param([_SIGNED], [_REDACTED], id="vcrpys-list-of-values"),
        pytest.param(_SIGNED, _REDACTED, id="a-single-value"),
        pytest.param(None, None, id="no-text"),
    ],
)
def test_a_recorded_redirect_has_its_signed_location_redacted(value: object, expected: object) -> None:
    """Redact the secret query values in ``Location`` and ``Content-Location``, as in a recorded request's URI."""
    response: dict[str, object] = {"headers": {"Location": value, "content-location": value}}
    recorded = CassetteFilter().before_record_response(response)
    assert recorded == {"headers": {"Location": expected, "content-location": expected}}


#: A token exchange's answer, as the cassette records it, before and after: its secret fields' values as ``***``.
_EXCHANGE_ANSWERS = [
    pytest.param(
        b'{"tokens": [{"access_token": "a"}], "expires_in": 60}',
        b'{"tokens": [{"access_token": "***"}], "expires_in": 60}',
        id="json-at-any-depth",
    ),
    pytest.param(b"access_token=a&scope=read", b"access_token=***&scope=read", id="form"),
    pytest.param(b'{"expires_in": 60}', b'{"expires_in": 60}', id="json-naming-no-secret"),
    pytest.param(b"a-bare-token", b"a-bare-token", id="neither"),
]


@pytest.mark.parametrize(("body", "recorded"), _EXCHANGE_ANSWERS)
def test_an_auths_own_exchange_is_answered_with_its_secret_fields_redacted(body: bytes, recorded: bytes) -> None:
    """Record a token exchange's answer with each secret-named field's value as ``***``, for the flow to replay.

    Its ``Content-Length`` goes once that changed the body's length.
    """
    length = str(len(body))
    response: dict[str, object] = {"headers": {"Content-Length": [length]}, "body": {"string": body}}
    with AUTH_SENDING.set("exchange"):
        CassetteFilter().before_record_response(response)

    kept = {"Content-Length": [length]} if recorded == body else {}
    assert response == {"headers": kept, "body": {"string": recorded}}


@pytest.mark.parametrize(
    ("sending", "body"),
    [
        pytest.param(None, {"string": b"access_token=a"}, id="no-exchange"),
        pytest.param("exchange", {"string": "access_token=a"}, id="a-body-not-bytes"),
        pytest.param("exchange", None, id="no-body"),
    ],
)
def test_any_other_answer_keeps_its_body(sending: Literal["exchange"] | None, body: object) -> None:
    """Leave a body alone outside a token exchange, and one vcrpy did not record as bytes."""
    response: dict[str, object] = {"body": body}
    with AUTH_SENDING.set(sending):
        CassetteFilter().before_record_response(response)

    assert response == {"body": body}


def test_a_response_without_headers_is_left_alone() -> None:
    """Return a recorded response that has no header mapping unchanged."""
    response: dict[str, object] = {"status": {"code": 200}}
    assert CassetteFilter().before_record_response(response) == {"status": {"code": 200}}


class _FlowAuth(CachedTokenAuth):
    """A token auth that mints through the client's own stack, so its hop passes the middleware."""

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        del request
        response = yield httpx2.Request("POST", _MINT_URL)
        yield Minted(response.json()["token"], 3600.0)


async def test_a_token_mint_is_skipped_and_the_call_itself_is_recorded() -> None:
    """Return ``None`` for the hop an auth flow sends to mint, and the request for the call it was minted for."""
    cassettes = CassetteFilter()
    recorded: dict[str, bool] = {}

    def token(request: httpx2.Request) -> httpx2.Response:
        recorded["mint"] = cassettes.before_record_request(_VcrRequest(str(request.url))) is not None
        return httpx2.Response(200, json={"token": "t"})

    def answer(request: httpx2.Request) -> httpx2.Response:
        recorded["call"] = cassettes.before_record_request(_VcrRequest(str(request.url))) is not None
        return httpx2.Response(200, content=b"ok")

    fake = FakeTransport().reply("POST", "/token", token).reply("GET", "/data", answer)
    client = Client(
        base_url=_BASE,
        policy=CallPolicy(rate=Rate.per_second(1000)),
        auth=_FlowAuth(),
        http=HttpOptions(transport=fake),
        middleware=(cassettes,),
    )
    assert await client.get("data", expect=as_bytes) == b"ok"
    assert recorded == {"mint": False, "call": True}
