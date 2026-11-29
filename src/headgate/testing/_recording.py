# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Recorded-fixture hygiene: keep credentials and token mints out of vcrpy / pytest-recording cassettes.

:class:`CassetteFilter` builds a vcrpy configuration from what headgate already knows is secret: the credential
headers, the query parameters :func:`headgate._url.is_secret_param` names (the well-known ones and every name a
``QueryParamAuth`` registered), and what each auth or middleware declares
(a :class:`~headgate.security.CredentialCarrier`). What an auth flow sends to acquire a credential, a client marks for
as long as it sends it (:data:`headgate._auth.AUTH_SENDING`), and the hooks read that mark:

* a ``CachedTokenAuth``'s mint is left out, whatever it sends (its hops, a vendor SDK's request of its own), since a
  token response is a credential and the auth can be seeded with a token when replaying;
* an auth's own token exchange, whose auth has nothing to seed, is recorded without its body, and its answer with the
  value of every secret-named field (a JSON document's at any depth, a form's) as ``***``: a replay matches it by its
  method and URL, and hands the flow a token it can send, so the client replays without the network, and no secret is
  written down.

The recipe, with pytest-recording::

    CASSETTES = CassetteFilter(auths=(my_auth,))

    @pytest.fixture(scope="module")
    def vcr_config() -> dict[str, object]:
        return CASSETTES.vcr_config()

The configuration alone does it, so a client an SDK builds is tested as it is, with no middleware of the filter's. A
skipped mint is not replayed, so seed the auth with a token when replaying (``CachedTokenAuth.seed``), and build the
filter with ``replaying=True`` then: an unseeded mint fails the test instead of reaching the network. The filter is a
:class:`~headgate.Middleware` too, which, given to a client, refuses such a mint's hop when replaying before the stack
sends it.

vcrpy 8.3 and later patch httpx2's own transports (``httpx2.AsyncHTTPTransport``, which headgate's default network
transport is, and ``httpx2.MockTransport``), below headgate's whole stack: a cassette holds each send as it went on
the wire, once per attempt, and replays it there, so retries, the cache and the rate budget run over a replay as they
do over the network. A custom network transport (``headgate.curl.AsyncCurlTransport``, a
:class:`~headgate.testing.FakeTransport`) is not patched, and is neither recorded nor replayed. headgate's own tests
record and replay through real vcrpy. The filter itself depends on neither vcrpy nor pytest-recording, only on the
shape of their hooks.
"""

import json
from collections.abc import Callable, Collection, Iterable, Mapping, MutableMapping
from typing import ClassVar, Final, Protocol, final
from urllib.parse import parse_qsl, urlencode

import httpx2

from headgate._auth import AUTH_SENDING
from headgate._core import CredentialCarrier, check_kind, check_names, check_not_letters, sealed
from headgate._middleware import Next
from headgate._url import is_secret_param, sanitize_url
from headgate.security._credentials import check_declarations

__all__ = ["CassetteFilter", "RecordedRequest"]

#: The request headers that carry a credential whatever the auth: filtered from every recorded request.
_CREDENTIAL_HEADERS = ("authorization", "proxy-authorization", "cookie")

#: The response headers whose URL may carry a signed query, redacted as a recorded request's URI is.
_URL_HEADERS = frozenset({"location", "content-location"})

#: What ``auths=`` takes, for the refusal of anything else.
_AUTHS_WANTED: Final = "auths or middleware that declare credential_headers and credential_params"

#: What a secret-named field of a recorded token exchange's answer holds in its place.
_REDACTED: Final = "***"


class RecordedRequest(Protocol):
    """The part of a vcrpy request :meth:`CassetteFilter.before_record_request` reads and rewrites."""

    uri: str
    body: bytes | None


@final
@sealed("configure it with auths=, headers=, params= and replaying=")
class CassetteFilter:
    """Filters for a vcrpy cassette that keep headgate's credentials and token mints out of it. See the module."""

    credential_headers: ClassVar = frozenset[str]()
    credential_params: ClassVar = frozenset[str]()

    def __init__(
        self,
        *,
        auths: Iterable[CredentialCarrier] = (),
        headers: Collection[str] = (),
        params: Collection[str] = (),
        replaying: bool = False,
    ) -> None:
        """Filter the credentials *auths* declare, plus *headers* and query *params* named here.

        Each of *auths* is an auth or a middleware (a :class:`~headgate.security.CredentialCarrier`), which contributes
        the headers and parameters it declares; name any other credential in *headers* and *params*.

        *replaying* (for ``record_mode="none"``) makes a ``CachedTokenAuth``'s mint fail the test with an
        ``AssertionError``: a mint is never recorded, so vcrpy would let it reach the network, with the auth's secret.
        An auth's own token exchange is recorded, and replayed, either way.
        """
        check_kind("replaying", replaying, bool, "a bool")
        check_kind("auths", auths, Iterable, _AUTHS_WANTED)
        self._replaying = replaying
        check_names("headers", headers, "a collection of header names, such as ('x-api-key',)")
        check_names("params", params, "a collection of query parameter names, such as ('api_key',)")
        check_not_letters("CassetteFilter(headers=)", headers)
        check_not_letters("CassetteFilter(params=)", params)
        header_names = {name.lower() for name in (*_CREDENTIAL_HEADERS, *headers)}
        param_names = set(params)
        for auth in auths:
            check_kind("auths", auth, CredentialCarrier, _AUTHS_WANTED)
            check_declarations(
                type(auth).__qualname__,
                credential_headers=auth.credential_headers,
                credential_params=auth.credential_params,
            )
            header_names.update(name.lower() for name in auth.credential_headers)
            param_names.update(auth.credential_params)
        self.filter_headers = tuple(sorted(header_names))
        self.filter_query_parameters = tuple(sorted(param_names))

    def vcr_config(self) -> dict[str, object]:
        """Return the vcrpy configuration: the header and query filters and the two record hooks."""
        return {
            "filter_headers": list(self.filter_headers),
            "filter_query_parameters": list(self.filter_query_parameters),
            "before_record_request": self.before_record_request,
            "before_record_response": self.before_record_response,
        }

    def before_record_request[R: RecordedRequest](self, request: R) -> R | None:
        """Return *request* with every secret query value and URL userinfo redacted, or ``None`` for a mint's.

        vcrpy applies this hook to a request before matching it too, so a live request and its recording compare
        equal however its credential changes. A ``CachedTokenAuth``'s mint, whatever sends it, is told by the mark its
        client sets while it mints, so the configuration alone keeps it out of the cassette; an auth's own token
        exchange, told the same way, is recorded and matched without its body, where its secret is.

        :raises AssertionError: for a mint's request, when replaying: vcrpy sends a request this skips on to the
            network.
        """
        sending = AUTH_SENDING.get()
        if sending == "mint":
            if self._replaying:
                raise AssertionError(_unreplayable(request.uri))
            return None
        if sending == "exchange":
            request.body = b""
        request.uri = sanitize_url(request.uri)
        return request

    def before_record_response(self, response: MutableMapping[str, object]) -> MutableMapping[str, object]:
        """Return the recorded *response* without its credentials, which a server may issue or echo.

        That drops ``Set-Cookie`` and every header the filter names, and redacts the secret query values in a
        ``Location`` or ``Content-Location``, such as a signed download URL. An auth's own token exchange's answer has
        the value of every secret-named field (a JSON document's, at any depth, or a form's) recorded as ``***``, and
        no ``Content-Length`` once that changed its length.
        """
        dropped = {"set-cookie", *self.filter_headers}
        body = response.get("body")
        if AUTH_SENDING.get() == "exchange" and isinstance(body, MutableMapping):
            recorded = body.get("string")
            if isinstance(recorded, bytes) and (redacted := _without_secrets(recorded, self._secret)) != recorded:
                body["string"] = redacted
                dropped.add("content-length")
        headers = response.get("headers")
        if isinstance(headers, Mapping):
            response["headers"] = {
                name: _redacted(value) if str(name).lower() in _URL_HEADERS else value
                for name, value in headers.items()
                if str(name).lower() not in dropped
            }
        return response

    def _secret(self, name: str) -> bool:
        """Return whether a field named *name* holds a credential: a secret parameter's name, or one named here."""
        return is_secret_param(name) or name in self.filter_query_parameters

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send *request*, unless it is a mint's when replaying, which fails the test before it is sent.

        :raises AssertionError: for a ``CachedTokenAuth``'s mint hop, when replaying.
        """
        if self._replaying and AUTH_SENDING.get() == "mint":
            raise AssertionError(_unreplayable(str(request.url)))
        return await call_next(request)


def _unreplayable(url: str) -> str:
    """Return why a mint's request to *url* fails a replay: it was never recorded, so it would reach the network."""
    return (
        f"a token mint ({sanitize_url(url)}) is never recorded, so it cannot be replayed: seed the auth with a token "
        "when replaying (CachedTokenAuth.seed)"
    )


def _without_secrets(body: bytes, secret: Callable[[str], bool]) -> bytes:
    """Return *body* with the value of each field *secret* names as ``***``: a JSON document's, else a form's.

    A body that is neither, or names no such field, is returned as it is.
    """
    try:
        document = json.loads(body)
    except ValueError:
        pairs = parse_qsl(body.decode("latin-1"), keep_blank_values=True)
        if not any(secret(name) for name, _ in pairs):
            return body
        return urlencode([(name, _REDACTED if secret(name) else value) for name, value in pairs], safe="*").encode()
    redacted = _json_without_secrets(document, secret)
    return body if redacted == document else json.dumps(redacted).encode()


def _json_without_secrets(value: object, secret: Callable[[str], bool]) -> object:
    """Return a JSON *value* with the value of every member *secret* names, at any depth, as ``***``."""
    if isinstance(value, dict):
        return {key: _REDACTED if secret(key) else _json_without_secrets(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_without_secrets(item, secret) for item in value]
    return value


def _redacted(value: object) -> object:
    """Return a recorded header *value* (vcrpy keeps a list of them) with each URL's secret query values redacted."""
    if isinstance(value, list):
        return [sanitize_url(item) if isinstance(item, str) else item for item in value]
    return sanitize_url(value) if isinstance(value, str) else value
