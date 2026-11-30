# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Recorded-fixture hygiene: keep credentials and token mints out of vcrpy / pytest-recording cassettes.

:class:`CassetteFilter` builds a vcrpy configuration from what headgate already knows is secret: the credential
headers, the query parameters :func:`headgate._url.is_secret_param` names (the well-known ones and every name a
``QueryParamAuth`` registered), and what each auth or middleware declares
(a :class:`~headgate.security.CredentialCarrier`). Its hooks skip whatever a ``CachedTokenAuth`` sends while it mints
a token (the hops its mint yields, and a vendor SDK's request from inside the mint), and whatever an auth flow's own
code sends through a client of its own, which the client marks for as long as either runs
(:data:`headgate.security._credentials.AUTH_SENDING`): a token response is a credential, and not the endpoint's
answer. A request an auth flow marks as its own (``Auth.own_request``) is refused, recording or replaying, before vcrpy
sends it on: no replay can serve it, so a cassette holds the API's calls, made under an auth that sends none.

The recipe, with pytest-recording, whose fixtures say whether vcrpy replays the test's cassette: under
``--record-mode=none``, its default, and under ``once`` when the cassette exists::

    @pytest.fixture
    def vcr_config(record_mode: str, vcr_cassette_dir: str, default_cassette_name: str) -> dict[str, object]:
        recorded = Path(vcr_cassette_dir, f"{default_cassette_name}.yaml").exists()
        replaying = record_mode == "none" or (record_mode == "once" and recorded)
        return CassetteFilter(auths=(my_auth,), replaying=replaying).vcr_config()

The configuration alone does it, so a client an SDK builds is tested as it is, with no middleware of the filter's. A
skipped mint is not replayed, so seed the auth with a token when replaying (``CachedTokenAuth.seed``), and build the
filter with ``replaying=True`` then: an unseeded mint fails the test instead of reaching the network, as does what a
flow's own code sends. The filter is a :class:`~headgate.Middleware` too, which, given to a client, refuses an auth
flow's own request, and a mint's hop when replaying, before the stack sends it.

vcrpy 8.3 and later patch httpx2's own transports (``httpx2.AsyncHTTPTransport``, which headgate's default network
transport is, and ``httpx2.MockTransport``), below headgate's whole stack: a cassette holds each send as it went on
the wire, once per attempt, and replays it there, so retries, the cache and the rate budget run over a replay as they
do over the network. A custom network transport (``headgate.curl.AsyncCurlTransport``, a
:class:`~headgate.testing.FakeTransport`) is not patched, and is neither recorded nor replayed. headgate's own tests
record and replay through real vcrpy. The filter itself depends on neither vcrpy nor pytest-recording, only on the
shape of their hooks.
"""

from collections.abc import Collection, Iterable, Mapping, MutableMapping
from typing import ClassVar, Final, Protocol, final

import httpx2

from headgate._auth import AUTH_SENDING
from headgate._core import CredentialCarrier, check_kind, check_names, check_not_letters, sealed
from headgate._middleware import Next
from headgate._url import sanitize_url
from headgate.security._credentials import AUTH_HOP, Sender, check_declarations

__all__ = ["CassetteFilter", "RecordedRequest"]

#: The request headers that carry a credential whatever the auth: filtered from every recorded request.
_CREDENTIAL_HEADERS = ("authorization", "proxy-authorization", "cookie")

#: The response headers whose URL may carry a signed query, redacted as a recorded request's URI is.
_URL_HEADERS = frozenset({"location", "content-location"})

#: What ``auths=`` takes, for the refusal of anything else.
_AUTHS_WANTED: Final = "auths or middleware that declare credential_headers and credential_params"


class RecordedRequest(Protocol):
    """The part of a vcrpy request :meth:`CassetteFilter.before_record_request` reads and rewrites."""

    uri: str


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

        *replaying* (for ``record_mode="none"``) makes a mint, and what an auth flow's own code sends, fail the test
        with an ``AssertionError``: neither is ever recorded, so vcrpy would let it reach the network, with the auth's
        secret. A request a flow marks as its own fails the test whatever *replaying* says.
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
        equal however its credential changes. What a ``CachedTokenAuth`` sends while it mints, and what an auth flow's
        own code sends, whatever sends it, is told by the mark the client sets for as long as either runs, so the
        configuration alone keeps it out of the cassette.

        :raises AssertionError: for a request a flow marked as its own, recording or replaying, and for a mint's
            request or what the flow's code sends, when replaying: vcrpy sends a request this skips on to the network.
        """
        sending = AUTH_SENDING.get()
        if sending is Sender.OWN:
            raise AssertionError(_unrecordable(request.uri))
        if sending is not None:
            if self._replaying:
                raise AssertionError(_unreplayable(request.uri, sending))
            return None
        request.uri = sanitize_url(request.uri)
        return request

    def before_record_response(self, response: MutableMapping[str, object]) -> MutableMapping[str, object]:
        """Return the recorded *response* without its credentials, which a server may issue or echo.

        That drops ``Set-Cookie`` and every header the filter names, and redacts the secret query values in a
        ``Location`` or ``Content-Location``, such as a signed download URL.
        """
        headers = response.get("headers")
        if isinstance(headers, Mapping):
            dropped = {"set-cookie", *self.filter_headers}
            response["headers"] = {
                name: _redacted(value) if str(name).lower() in _URL_HEADERS else value
                for name, value in headers.items()
                if str(name).lower() not in dropped
            }
        return response

    async def __call__(self, request: httpx2.Request, call_next: Next) -> httpx2.Response:
        """Send *request*, unless it is an auth flow's own, or a mint's hop when replaying, which fails the test unsent.

        :raises AssertionError: for a request a flow marked as its own, and for a ``CachedTokenAuth``'s mint hop when
            replaying.
        """
        sender = request.extensions.get(AUTH_HOP)
        if sender is Sender.OWN:
            raise AssertionError(_unrecordable(str(request.url)))
        if self._replaying and sender is not None:
            raise AssertionError(_unreplayable(str(request.url), Sender.MINT))
        return await call_next(request)


def _unreplayable(url: str, sender: Sender) -> str:
    """Return why what an auth sends of its own to *url* fails a replay: never recorded, it would reach the network.

    *sender* says what sent it: a mint, which a replay seeds, or an auth flow's own code, which it swaps.
    """
    shown = sanitize_url(url, every_value=True)
    if sender is Sender.MINT:
        return (
            f"a token mint ({shown}) is never recorded, so it cannot be replayed: seed the auth with a token when "
            "replaying (CachedTokenAuth.seed)"
        )
    return (
        f"a request an auth flow's own code sends ({shown}) is never recorded, so it cannot be replayed: replay under "
        "an auth that sends none, such as a BearerAuth holding a test token"
    )


def _unrecordable(url: str) -> str:
    """Return why an auth flow's own request to *url* fails a recording and a replay: no cassette holds it."""
    return (
        f"an auth flow's own request ({sanitize_url(url, every_value=True)}) is never recorded, so no cassette can "
        "replay it: record and replay the API's calls under an auth that sends none, such as a BearerAuth holding a "
        "token obtained beforehand"
    )


def _redacted(value: object) -> object:
    """Return a recorded header *value* (vcrpy keeps a list of them) with each URL's secret query values redacted."""
    if isinstance(value, list):
        return [sanitize_url(item) if isinstance(item, str) else item for item in value]
    return sanitize_url(value) if isinstance(value, str) else value
