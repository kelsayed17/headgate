# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Credentials stay on trusted origins: one request hook, run before every hop.

A credential may be sent only to ``base_url``'s origin and the origins in ``SecurityOptions.trusted_origins``. httpx2
runs request hooks after the auth flow has stamped the request and before every hop it sends, so
:class:`CredentialGuard` sees the first request (an absolute cursor URL included), every redirect hop and every hop an
auth flow yields. On any of them addressed elsewhere it removes:

* every header and query parameter the client's auth declares it stamps (every auth is a :class:`~headgate.Auth`,
  which declares them);
* ``Authorization`` and ``Proxy-Authorization``, whatever the auth, so a caller's own header does not reach another
  origin either. httpx2 itself drops ``Authorization`` only on a cross-origin redirect, not on a
  first request to an absolute URL;
* ``Cookie``. A client that keeps a cookie jar (``HttpOptions(cookies=True)``) then gets back what the jar holds for
  the hop's origin, since the jar scopes the cookies it stores to their domains; a ``Cookie`` header set explicitly
  (client-wide or on the call) is not the jar's, and stays off.
* every header the client sets on all its requests (``HttpOptions.headers``), where a static key is often configured,
  except ``User-Agent``, ``Content-Type`` and the content negotiation headers (``Accept``, ``Accept-Encoding``,
  ``Accept-Language``), which name the client, the body and the format it wants, never a caller, and the headers that
  frame the request (``Host``, ``Connection``, ``Content-Length``, ``Transfer-Encoding``): the request would be
  malformed without them.
* the same, for every header a view sets (``with_options(headers=...)``), and for every header the call set itself
  (``headers=``) on a hop addressed to another origin than the one the call named: a redirect, or a later page of a
  walk, whose URL the server chose (:class:`~headgate._core.ExplicitHeaders`). A call that names another origin's URL
  itself still sends it its own headers.

The request is still sent, unsigned: a provider may hand out a signed download URL on another host. A header of one of
those names that the call set itself is removed too, since nothing on the request tells the two apart; a credential
meant for another origin needs that origin in ``trusted_origins``.

**An auth flow's own hops** (requests a :class:`~headgate.CachedTokenAuth` mint yields, and any other request a flow
yields that is not the call's, its own token exchange) are held to the origin each addresses, marked with
:data:`PINNED_ORIGIN`: a redirect to any other origin is refused as :class:`~headgate.errors.ForbiddenDestinationError`
before it is sent, rather than followed unsigned, since a hop's credentials are not only what the guard knows to remove
(a client secret in a header of the flow's own, or in the form body, which httpx2 sends again on a 307 or 308). A
mint's hops carry the credentials the mint needs to the token endpoint its code addressed, so that origin is trusted
for them (:data:`CHAIN_ORIGIN`). A flow's own exchange is trusted as any request is, since its origin may be one a
server named (a 401's ``Bearer realm``): the credentials are withheld unless it is ``base_url``'s or a trusted one.

**A body an auth's hook rewrote** (marked with :data:`BODY_STAMPED`: a token an ``attach`` put in the form) goes to
trusted origins only, for the same reason: a hop to any other origin that sends it, a 307 or 308 redirect or a call
naming that origin, is refused as :class:`~headgate.errors.ForbiddenDestinationError` before it is sent, since nothing
here can take a credential out of a body. A hop sends a body when its stream holds one, whatever frames it: curl frames
a body itself. What a ``sign`` writes goes out on a copy of the hop, to a trusted origin alone, so a redirect sends the
call's own request again, with nothing ``sign`` wrote.

**A middleware's credentials**, and a :class:`~headgate.SigningAuth`'s signature, follow the same rule. Both are
stamped inside the transport stack, once per attempt, after the request hooks, so they would reach a cross-origin
redirect hop after the hook had checked it. A middleware declares what it stamps (``credential_headers`` and
``credential_params``, a :class:`~headgate.security.CredentialCarrier`; the client refuses one that does not), and
those names are removed from any hop not addressed to ``base_url``'s origin or a trusted one: the guard runs a second
time below the last middleware and the signature, where their output is visible. That pass trusts no auth flow's chain
origin for a middleware's credentials, since the middleware did not choose it. The signer signs no hop the guard does
not trust, which goes out unsigned, as the guard would send it, with the body it had.
"""

from typing import TYPE_CHECKING, Final

import httpx2

from headgate._core import (
    EXPLICIT_HEADERS,
    UNDECLARABLE,
    ExplicitHeaders,
    check_not_letters,
    origin_text,
    refuse_undeclarable,
)
from headgate._url import register_secret_params, without_query_names
from headgate.errors import ForbiddenDestinationError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from http.cookiejar import CookieJar

    from headgate._auth import Auth
    from headgate._middleware import Middleware
    from headgate._options import HttpOptions

__all__ = ["CHAIN_ORIGIN", "PINNED_ORIGIN", "CredentialGuard", "check_declarations"]

#: The request extension holding the origin (as :func:`~headgate._core.origin_text`) a hop chain may carry credentials
#: to besides the trusted ones: a ``CachedTokenAuth`` mint's hops, whose origin the mint's code chose. httpx2 hands a
#: request's extensions to the redirects that follow it.
CHAIN_ORIGIN: Final = "headgate.chain_origin"

#: The request extension holding the origin (as :func:`~headgate._core.origin_text`) a hop chain may not leave: set on
#: each request an auth flow yields to acquire a credential (a mint's hop, the flow's own token exchange), so a redirect
#: off it is refused. It trusts nothing.
PINNED_ORIGIN: Final = "headgate.pinned_origin"

#: The request extension naming the hook (``Class.hook``) that rewrote a request's body, which may hold the credential
#: (a key, a signature, a token in the form): the guard sends that body to a trusted origin only. httpx2 hands a
#: request's extensions to the redirects that follow it, and sends the body again on a 307 or a 308.
BODY_STAMPED: Final = "headgate.body_stamped"

#: The headers withheld from an untrusted origin whatever the client's auth declares.
_ALWAYS_WITHHELD: Final = frozenset({"authorization", "proxy-authorization", "cookie"})


def check_declarations(owner: str, **declared: object) -> None:
    """Raise ``TypeError`` unless every value in *declared* is a frozenset of names (``str``), naming *owner*.

    A declared header that is never a credential raises ``ValueError`` (:func:`~headgate._core.refuse_undeclarable`).
    A bare ``str`` iterates as its letters, so ``credential_headers = "x-api-key"`` would withhold no real header, and
    so would ``frozenset("x-api-key")``, a set of nothing but letters (:func:`~headgate._core.check_not_letters`).
    """
    for attribute, names in declared.items():
        if not (isinstance(names, frozenset) and all(isinstance(name, str) for name in names)):
            msg = f"{owner}.{attribute} must be a frozenset of names, not {type(names).__name__}"
            raise TypeError(msg)
        check_not_letters(f"{owner}.{attribute}", names)
        if attribute == "credential_headers":
            refuse_undeclarable(f"{owner}.{attribute}", names)


class CredentialGuard:
    """A request hook removing credentials from any hop addressed to an origin that is not trusted.

    What the auth and the middleware stamp is read once, when the guard is built. The client runs it as a request
    hook and, when it has middleware or a ``SigningAuth``, again below the last middleware and the signature (see the
    module docstring).
    """

    __slots__ = (
        "_cookie_jar",
        "_headers",
        "_middleware_headers",
        "_middleware_params",
        "_params",
        "_sets_host",
        "_trusted",
    )

    def __init__(
        self,
        *,
        auth: Auth | None,
        base_url: httpx2.URL,
        http: HttpOptions,
        middleware: Sequence[Middleware] = (),
        cookie_jar: CookieJar | None,
    ) -> None:
        """Trust *base_url*'s origin and *http*'s ``trusted_origins``; withhold what *auth*, *http*, *middleware* carry.

        *http*'s are each header in its ``headers`` but ``User-Agent``, ``Content-Type``, the content negotiation
        headers and the ones that frame a request (a ``Host`` set for ``base_url`` is renamed for the hop's origin),
        and *middleware*'s what each declares. *cookie_jar* is the jar the client keeps, if any, whose
        cookies for the hop's origin replace a withheld ``Cookie``. The query parameters *auth* and *middleware*
        declare are registered as secret, so every URL headgate shows, httpx2's own log line included, redacts them.

        :raises TypeError: for an *auth* whose declarations are not frozensets of names.
        :raises ValueError: for an *auth* that declares a header that is never a credential.
        """
        headers = set(_ALWAYS_WITHHELD)
        headers.update({name.lower() for name in http.headers} - UNDECLARABLE)
        params = frozenset[str]()
        if auth is not None:
            check_declarations(
                type(auth).__name__,
                credential_headers=auth.credential_headers,
                credential_params=auth.credential_params,
            )
            headers.update(name.lower() for name in auth.credential_headers)
            params = auth.credential_params
        self._headers = frozenset(headers)
        # A client-wide Host names base_url's origin, or a trusted one, never another the client is sent to.
        self._sets_host = "host" in {name.lower() for name in http.headers}
        self._params = params
        self._cookie_jar = cookie_jar
        self._middleware_headers = frozenset(name.lower() for item in middleware for name in item.credential_headers)
        self._middleware_params = frozenset(name for item in middleware for name in item.credential_params)
        register_secret_params(params | self._middleware_params)
        trusted = (httpx2.Origin(origin) for origin in http.security.trusted_origins)
        self._trusted = frozenset({base_url.origin, *trusted})

    def trusts(self, request: httpx2.Request) -> bool:
        """Return whether *request* may carry credentials: it is addressed to a trusted origin or its chain's own."""
        origin = request.url.origin
        if origin in self._trusted:
            return True
        chain = request.extensions.get(CHAIN_ORIGIN)
        return isinstance(chain, str) and chain == origin_text(origin)

    async def __call__(self, request: httpx2.Request) -> None:
        """Remove the credentials from *request* unless it is addressed to a trusted origin.

        The middleware's are removed unless the origin is ``base_url``'s or a trusted one; a mint's chain origin is
        trusted for the auth's credentials only.

        :raises ForbiddenDestinationError: for an auth flow's hop redirected off the origin it is pinned to, and for a
            hop to an origin it does not trust that carries a body the auth's hook rewrote.
        """
        origin = request.url.origin
        # A chain origin pins too, wherever it was set.
        pinned = request.extensions.get(PINNED_ORIGIN, request.extensions.get(CHAIN_ORIGIN))
        if isinstance(pinned, str) and pinned != origin_text(origin):
            what = (
                "a token mint's redirect"
                if CHAIN_ORIGIN in request.extensions
                else "the redirect of an auth flow's own request (a token exchange)"
            )
            msg = (
                f"refused to follow {what} from {pinned} to {origin_text(origin)}: its headers and body, which may "
                f"hold a client secret, go only to the origin its flow addressed. A flow that means to go there yields "
                f"that request itself"
            )
            raise ForbiddenDestinationError(msg)
        if origin not in self._trusted:
            _remove(request, self._middleware_headers, self._middleware_params)
        if not self.trusts(request):
            stamped = request.extensions.get(BODY_STAMPED)
            if stamped and sends_body(request):
                msg = (
                    f"refused to send {origin_text(origin)} the body {stamped} rewrote: the guard takes a credential "
                    "off an origin it does not trust from the headers and the query, never from a body. Trust the "
                    "origin (SecurityOptions(trusted_origins=)) if the credential is meant for it"
                )
                raise ForbiddenDestinationError(msg)
            _remove(request, self._headers, self._params)
            explicit = request.extensions.get(EXPLICIT_HEADERS)
            withheld = explicit.withheld_at(origin) if isinstance(explicit, ExplicitHeaders) else frozenset[str]()
            _remove(request, withheld - UNDECLARABLE, frozenset())
            own = isinstance(explicit, ExplicitHeaders) and origin == explicit.origin and "host" in explicit.call
            if (self._sets_host or "host" in withheld) and not own:
                # A Host set for another origin names this one, as httpx2 renames it on a redirect; the one the call
                # set for the origin it named is the call's own.
                request.headers["Host"] = request.url.netloc.decode("ascii")
            if self._cookie_jar is not None:
                httpx2.Cookies(self._cookie_jar).set_cookie_header(request)


def sends_body(request: httpx2.Request) -> bool:
    """Return whether *request* sends a body: its stream is anything but an empty ``httpx2.ByteStream``.

    Its framing headers do not tell: curl frames the stream itself, so a body a hook wrote with no ``Content-Length``
    goes out all the same.
    """
    stream = request.stream
    return not isinstance(stream, httpx2.ByteStream) or any(stream)


def _remove(request: httpx2.Request, headers: frozenset[str], params: frozenset[str]) -> None:
    """Remove *headers* and the query parameters *params* (by decoded name) from *request*, the rest as written."""
    for name in headers:
        request.headers.pop(name, None)
    request.url = without_query_names(request.url, params)
